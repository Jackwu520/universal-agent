"""`session_send` 审批链路端到端测试（真实 ToolExecutor + 假审批器 + 假发送回调）。

口径（2026-12-24 已拍板）：
- `session_send` 静态 `DESTRUCTIVE` → 风险 R4 → 默认 `PermissionMode.ALLOW` 也必弹审批，
  `must_confirm=True`、`remember=False`（`full_auto_no_ask` 也不放行）。
- 无审批器 / 审批被拒 / 审批超时 → fail-closed，发送回调一次都不能被调用。
- 普通只读 `session_list` 不弹审批，无审批器也能直接成功。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from universal_agent.kernel.clock import SystemClock
from universal_agent.kernel.errors import ErrorCode, SessionError
from universal_agent.kernel.execution import ToolExecution
from universal_agent.kernel.ids import SessionId
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.contracts import RiskLevel
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DangerLevel,
    DecisionKind,
    PermissionMode,
    Policy,
)
from universal_agent.security.policy import UnifiedAuthorizationPolicy
from universal_agent.security.service import AuthorizationService
from universal_agent.session.store import SessionMeta
from universal_agent.session.tools import build_session_tools
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.types import ToolContext

SESSION = "s_approval_current"
PEER = "s_approval_peer"


class RecordingApprover:
    def __init__(self, approved: bool = True, delay_s: float = 0.0) -> None:
        self.approved = approved
        self.delay_s = delay_s
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        return ApprovalOutcome(approved=self.approved)


class RecordingSender:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(
        self, target_session: str, text: str, *, from_session: str
    ) -> dict[str, Any]:
        self.calls.append((target_session, text, from_session))
        return {
            "ok": True,
            "session_id": target_session,
            "reason": "completed",
            "text": "目标会话已处理",
        }


class FakeStore:
    """同工作区两会话的内存存储：session_send 只用到 list_meta / read_meta（load 备用）。"""

    def __init__(self, tmp_path: Path) -> None:
        ws = str(tmp_path)
        self.metas = [
            SessionMeta(session_id=SESSION, title="当前会话", created=_created(0), cwd=ws),
            SessionMeta(session_id=PEER, title="另一个会话", created=_created(1), cwd=ws),
        ]

    async def list_meta(self) -> list[SessionMeta]:
        return list(self.metas)

    async def read_meta(self, session_id: SessionId) -> SessionMeta:
        for meta in self.metas:
            if meta.session_id == str(session_id):
                return meta
        raise SessionError(f"session not found: {session_id}", code=ErrorCode.SESSION_NOT_FOUND)

    async def load(self, session_id: SessionId) -> list[Any]:
        raise SessionError(f"session not found: {session_id}", code=ErrorCode.SESSION_NOT_FOUND)


def _created(offset: int) -> datetime:
    return datetime(2026, 12, 24, 12, 0, tzinfo=UTC) + timedelta(seconds=offset)


def _build(
    tmp_path: Path,
    *,
    approver: RecordingApprover | None = None,
    mode: PermissionMode = PermissionMode.ALLOW,
    full_auto_no_ask: bool = False,
    approval_timeout_s: float = 5.0,
) -> tuple[ToolExecutor, AuthorizationService]:
    registry = ToolRegistry()
    registry.extend(build_session_tools())
    base = Policy(mode=mode)
    authorization = AuthorizationService(
        tmp_path / ".ua" / "authorization.json", SystemClock(), Policy(mode=mode)
    )
    policy = UnifiedAuthorizationPolicy(authorization, session_id=SESSION, base=base)
    executor = ToolExecutor(
        registry,
        policy,
        approver=approver,
        approval_timeout_s=approval_timeout_s,
        full_auto_no_ask=full_auto_no_ask,
    )
    executor.begin_turn(1)
    return executor, authorization


def _ctx(tmp_path: Path, *, sender: RecordingSender | None = None) -> ToolContext:
    services: dict[str, object] = {"session_store": FakeStore(tmp_path)}
    if sender is not None:
        services["session_send"] = sender
    return ToolContext(session_id=SESSION, turn=1, step=1, services=services)


def _send_call(call_id: str = "c_send") -> ToolCallBlock:
    return ToolCallBlock(
        id=call_id,
        name="session_send",
        arguments={"session_id": PEER, "message": "帮我跑一下测试"},
    )


async def test_allow_mode_still_asks_and_runs_callback_after_approval(
    tmp_path: Path,
) -> None:
    approver = RecordingApprover(approved=True)
    sender = RecordingSender()
    executor, authorization = _build(tmp_path, approver=approver, mode=PermissionMode.ALLOW)
    call = _send_call()

    run = await executor.run(call, _ctx(tmp_path, sender=sender))

    assert not run.outcome.is_error, run.outcome.content
    assert run.execution is ToolExecution.EXECUTED
    assert len(approver.requests) == 1
    request = approver.requests[0]
    assert request.tool == "session_send"
    assert request.danger is DangerLevel.DESTRUCTIVE
    assert request.risk == "R4"
    assert request.must_confirm is True
    assert request.session_id == SESSION
    assert sender.calls == [(PEER, "帮我跑一下测试", SESSION)]
    value = run.outcome.value
    assert isinstance(value, dict)
    assert value["ok"] is True
    assert value["session_id"] == PEER

    # remember=False：直接问授权服务，同一调用在 ALLOW 档位下仍是逐次 ASK，不可复用。
    decision = await authorization.decide(
        "session_send",
        dict(call.arguments),
        DangerLevel.DESTRUCTIVE,
        session_id=SESSION,
        mode=PermissionMode.ALLOW,
    )
    assert decision.kind is DecisionKind.ASK
    assert decision.risk is RiskLevel.R4
    assert decision.must_confirm is True
    assert decision.remember is False


async def test_without_approver_is_denied_and_callback_not_called(tmp_path: Path) -> None:
    sender = RecordingSender()
    executor, _authorization = _build(tmp_path, approver=None, mode=PermissionMode.ALLOW)

    run = await executor.run(_send_call(), _ctx(tmp_path, sender=sender))

    assert run.outcome.is_error
    assert run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert run.execution is ToolExecution.NOT_EXECUTED
    assert sender.calls == []


async def test_rejected_approval_keeps_callback_uncalled(tmp_path: Path) -> None:
    approver = RecordingApprover(approved=False)
    sender = RecordingSender()
    executor, _authorization = _build(tmp_path, approver=approver)

    run = await executor.run(_send_call(), _ctx(tmp_path, sender=sender))

    assert run.outcome.is_error
    assert run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert run.execution is ToolExecution.NOT_EXECUTED
    assert len(approver.requests) == 1
    assert approver.requests[0].must_confirm is True
    assert sender.calls == []


async def test_timed_out_approval_keeps_callback_uncalled(tmp_path: Path) -> None:
    approver = RecordingApprover(approved=True, delay_s=0.3)
    sender = RecordingSender()
    executor, _authorization = _build(tmp_path, approver=approver, approval_timeout_s=0.02)

    run = await executor.run(_send_call(), _ctx(tmp_path, sender=sender))

    assert run.outcome.is_error
    assert run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert "timed out" in run.outcome.content
    assert sender.calls == []


async def test_readonly_session_list_succeeds_without_approver(tmp_path: Path) -> None:
    executor, _authorization = _build(tmp_path, approver=None)
    call = ToolCallBlock(id="c_list", name="session_list", arguments={})

    run = await executor.run(call, _ctx(tmp_path))

    assert not run.outcome.is_error, run.outcome.content
    assert run.execution is ToolExecution.EXECUTED
    value = run.outcome.value
    assert isinstance(value, dict)
    assert {item["session_id"] for item in value["sessions"]} == {SESSION, PEER}


async def test_full_auto_no_ask_and_approval_memory_do_not_bypass_r4(
    tmp_path: Path,
) -> None:
    approver = RecordingApprover(approved=True)
    sender = RecordingSender()
    executor, _authorization = _build(
        tmp_path,
        approver=approver,
        mode=PermissionMode.ALLOW,
        full_auto_no_ask=True,
    )
    ctx = _ctx(tmp_path, sender=sender)

    first = await executor.run(_send_call("c1"), ctx)
    second = await executor.run(_send_call("c2"), ctx)

    assert not first.outcome.is_error, first.outcome.content
    assert not second.outcome.is_error, second.outcome.content
    assert len(approver.requests) == 2, "R4 每次调用都要重新审批，不能被早先的批准复用"
    assert all(request.must_confirm for request in approver.requests)
    assert all(request.risk == "R4" for request in approver.requests)
    assert len(sender.calls) == 2
