"""持续运行下的授权边界：后台轮次不提升权限、不复用历史批准、无审批器一律拒绝。

这三种情况都是"无人值守时自动执行"最容易出事的地方，而且它们的失败方式不是报错，
是**悄悄执行了**：

- 后台续跑如果顺手把档位提到 allow，用户设的 ask / readonly 就等于没有；
- 重启后如果从事件流里捡回一条旧的 `approval/decided` 当授权，一个新进程就继承了
  上一次会话的许可——而那次许可的上下文早就不在了；
- 没有审批器时如果放行，等于所有高危工具在后台都免审批。

所以这里逐个钉住：READONLY 下即使审批器愿意批准也不执行；旧批准事件对新进程无效；
没有审批器时写文件与跑命令都 fail-closed。
"""

from __future__ import annotations

from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from fakes.product_kit import ScriptedApprover
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.goal import Goal, GoalPhase
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.bootstrap.persistent import (
    PersistentTaskDriver,
    RoundDisposition,
    RuntimeTaskHost,
)
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")


def _settings(
    tmp_path: Path,
    *,
    permission: PermissionMode = PermissionMode.ASK,
    allow_unattended: bool = False,
) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=permission,
        task_driver_allow_unattended_exec=allow_unattended,
    )


async def _runtime(
    tmp_path: Path,
    script: list[object],
    *,
    permission: PermissionMode = PermissionMode.ASK,
    allow_unattended: bool = False,
) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(
        _settings(tmp_path, permission=permission, allow_unattended=allow_unattended),
        llm=registry,
    )
    return runtime, fake


async def _seed_goal_with_old_approval(tmp_path: Path) -> str:
    """上一段会话：目标还活着；日志里留着一条"用户批准过 write_file"的事件。"""
    runtime, _ = await _runtime(tmp_path, [])
    try:
        log = await runtime.new_session(title="old-approval")
        log.goal_change(
            Goal(id="g1", objective="继续写报告", phase=GoalPhase.ACTIVE, max_rounds=3),
            operation="create",
            turn=0,
            step=0,
        )
        log.user_message("写报告")
        log.turn_start(1)
        log.step_start(1, 1)
        log.tool_call(
            "call_old", "write_file", {"path": "old.txt", "content": "old"}, turn=1, step=1
        )
        # 这是上一次会话里真实发生过的批准。新进程**不得**把它当成授权。
        log.approval_asked(
            "call_old",
            "write_file",
            "write",
            "mode=ask, write tool needs approval",
            {"path": "old.txt", "content": "old"},
        )
        log.approval_decided("call_old", approved=True, note="approved in the previous process")
        log.step_end(1, 1, finish="tool_calls")
        log.turn_end(1, TurnEndReason.COMPLETED)
        await log.flush(durable=True)
        return str(log.session_id)
    finally:
        await runtime.close()


def _result_codes(events: list) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for event in events:
        if event.type is not SessionEventType.TOOL_RESULT:
            continue
        message = event.message()
        code = event.data.get("code")
        out[str(getattr(message, "tool_call_id", ""))] = str(code) if code is not None else None
    return out


async def _drive(
    tmp_path: Path,
    sid: str,
    script: list[object],
    *,
    approver=None,
    permission: PermissionMode | None = None,
    settings_permission: PermissionMode = PermissionMode.ASK,
    allow_unattended: bool = False,
):
    runtime, fake = await _runtime(
        tmp_path,
        script,
        permission=settings_permission,
        allow_unattended=allow_unattended,
    )
    try:
        host = RuntimeTaskHost(runtime, approver=approver, permission=permission)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)
        assert await driver.sweep_once() == [sid]
        report = (await driver.await_rounds())[sid]
        events = (await runtime.open_session(sid)).events
        return fake, report, events
    finally:
        await runtime.close()


async def test_restart_does_not_reuse_a_previous_approval(tmp_path: Path) -> None:
    """上一次进程里的批准对新进程无效：同工具、不同参数的写操作仍然要问，没人问就拒绝。"""
    sid = await _seed_goal_with_old_approval(tmp_path)

    fake, report, events = await _drive(
        tmp_path,
        sid,
        [
            tool_stream([("call_new", "write_file", {"path": "new.txt", "content": "new"})]),
            text_stream("写不了"),
            text_stream("那算了"),
        ],
    )

    assert report.disposition is RoundDisposition.BLOCK
    assert report.detail is not None and "需要授权或权限被拒绝" in report.detail
    codes = _result_codes(events)
    assert codes.get("call_new") == str(ErrorCode.TOOL_DENIED)
    assert not (tmp_path / "new.txt").exists(), "历史批准不得扩大新进程的权限"
    assert fake.calls == 3


async def test_readonly_blocks_background_writes_even_with_an_eager_approver(
    tmp_path: Path,
) -> None:
    """READONLY 是策略层的 DENY：审批器愿意批准也不能执行（否则档位形同虚设）。"""
    sid = await _seed_goal_with_old_approval(tmp_path)
    approver = ScriptedApprover(approved=True)

    _, report, events = await _drive(
        tmp_path,
        sid,
        [
            tool_stream([("call_w", "write_file", {"path": "blocked.txt", "content": "x"})]),
            text_stream("被拒"),
            text_stream("那算了"),
        ],
        approver=approver,
        settings_permission=PermissionMode.READONLY,
    )

    assert report.disposition is RoundDisposition.BLOCK
    codes = _result_codes(events)
    assert codes.get("call_w") == str(ErrorCode.TOOL_DENIED)
    assert approver.requests == [], "READONLY 不该走到问人的那一步"
    assert not (tmp_path / "blocked.txt").exists()


async def test_background_host_can_only_tighten_permission_never_loosen(tmp_path: Path) -> None:
    """宿主自己声明的档位可以更严：settings=ALLOW、宿主=READONLY 时写操作仍被拒。"""
    sid = await _seed_goal_with_old_approval(tmp_path)
    approver = ScriptedApprover(approved=True)

    _, report, events = await _drive(
        tmp_path,
        sid,
        [
            tool_stream([("call_w", "write_file", {"path": "tight.txt", "content": "x"})]),
            text_stream("被拒"),
            text_stream("那算了"),
        ],
        approver=approver,
        permission=PermissionMode.READONLY,
        settings_permission=PermissionMode.ALLOW,
    )

    assert report.disposition is RoundDisposition.BLOCK
    assert _result_codes(events).get("call_w") == str(ErrorCode.TOOL_DENIED)
    assert approver.requests == []
    assert not (tmp_path / "tight.txt").exists()


async def test_no_approver_fails_closed_for_shell_commands(tmp_path: Path) -> None:
    """没有审批器时 shell（EXEC）不能因为"后台自动续跑"就被放行。"""
    sid = await _seed_goal_with_old_approval(tmp_path)

    _, report, events = await _drive(
        tmp_path,
        sid,
        [
            tool_stream(
                [("call_sh", "shell", {"command": "echo hi > shell_ran.txt", "timeout_s": 30})]
            ),
            text_stream("没有权限执行命令"),
            text_stream("那算了"),
        ],
    )

    assert report.disposition is RoundDisposition.BLOCK
    codes = _result_codes(events)
    assert codes.get("call_sh") == str(ErrorCode.TOOL_DENIED)
    assert not (tmp_path / "shell_ran.txt").exists(), "未经批准的 shell 不得执行"


# —— TASK-FIX-02：统一权限收窄 ——


async def test_foreground_request_cannot_loosen_settings_permission(tmp_path: Path) -> None:
    """settings=ASK 时请求里传 permission=ALLOW 不能把档位放宽。"""
    runtime, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("c1", "write_file", {"path": "loose.txt", "content": "x"})]),
            text_stream("没权限写"),
        ],
        permission=PermissionMode.ASK,
    )
    try:
        log = await runtime.new_session(title="loosen")
        agent = runtime.agent(log, permission=PermissionMode.ALLOW)
        agent.send("写文件")
        await agent.run_turn()
        events = log.events
        started = next(e for e in events if e.type is SessionEventType.TURN_START)
        assert started.data.get("permission") == str(PermissionMode.ASK)
        assert _result_codes(events).get("c1") == str(ErrorCode.TOOL_DENIED)
        assert not (tmp_path / "loose.txt").exists()
    finally:
        await runtime.close()


async def test_background_host_cannot_loosen_settings_permission(tmp_path: Path) -> None:
    """settings=ASK、宿主传 permission=ALLOW 且无审批器：宿主只能收窄，写操作仍被拒绝。"""
    sid = await _seed_goal_with_old_approval(tmp_path)
    _, report, events = await _drive(
        tmp_path,
        sid,
        [
            tool_stream([("call_w", "write_file", {"path": "loose-bg.txt", "content": "x"})]),
            text_stream("被拒"),
            text_stream("那算了"),
        ],
        permission=PermissionMode.ALLOW,
        settings_permission=PermissionMode.ASK,
    )
    assert report.disposition is RoundDisposition.BLOCK
    assert _result_codes(events).get("call_w") == str(ErrorCode.TOOL_DENIED)
    assert not (tmp_path / "loose-bg.txt").exists()


# —— P2-06：无沙盒条件下的后台执行安全 ——


async def _seed_shell_goal(tmp_path: Path) -> str:
    """建会话并立一个 active 目标（供后台驱动续跑）。"""
    runtime, _ = await _runtime(tmp_path, [], permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session(title="bg-exec")
        log.goal_change(
            Goal(id="g1", objective="跑个命令", phase=GoalPhase.ACTIVE, max_rounds=3),
            operation="create",
            turn=0,
            step=0,
        )
        await log.flush(durable=True)
        return str(log.session_id)
    finally:
        await runtime.close()


async def test_settings_allow_background_shell_still_requires_approval(tmp_path: Path) -> None:
    """settings=ALLOW + 后台驱动 + 无审批器：不得自动执行宿主命令（P2-06）。"""
    sid = await _seed_shell_goal(tmp_path)
    _, report, events = await _drive(
        tmp_path,
        sid,
        [
            tool_stream(
                [("call_sh", "shell", {"command": "echo hi > bg_shell.txt", "timeout_s": 30})]
            ),
            text_stream("没有审批"),
            text_stream("那算了"),
        ],
        settings_permission=PermissionMode.ALLOW,
    )
    assert report.disposition is RoundDisposition.BLOCK
    assert _result_codes(events).get("call_sh") == str(ErrorCode.TOOL_DENIED)
    assert not (tmp_path / "bg_shell.txt").exists(), "后台无人值守不得自动执行宿主机命令"
    asked = [e for e in events if e.type is SessionEventType.APPROVAL_ASKED]
    assert asked == [], "没有审批器时应直接 fail-closed，而不是停在等待审批"


async def test_settings_allow_background_shell_runs_when_explicitly_authorized(
    tmp_path: Path,
) -> None:
    """项目负责人显式开启 UA_TASK_DRIVER_ALLOW_UNATTENDED_EXEC 后，后台 shell 才可执行。"""
    sid = await _seed_shell_goal(tmp_path)
    _, report, events = await _drive(
        tmp_path,
        sid,
        [
            tool_stream(
                [("call_sh", "shell", {"command": "echo hi > allowed_bg.txt", "timeout_s": 30})]
            ),
            text_stream("跑完了"),
            text_stream("先到这里"),
        ],
        settings_permission=PermissionMode.ALLOW,
        allow_unattended=True,
    )
    assert report.disposition is not RoundDisposition.BLOCK
    assert (tmp_path / "allowed_bg.txt").exists()
    assert _result_codes(events).get("call_sh") != str(ErrorCode.TOOL_DENIED)


async def test_background_guard_asks_with_must_confirm_when_approver_present(
    tmp_path: Path,
) -> None:
    """有审批器时后台 ALLOW 的 shell 降级为逐次确认，并带 must_confirm 标记。"""
    sid = await _seed_shell_goal(tmp_path)
    approver = ScriptedApprover(approved=True)
    _, report, events = await _drive(
        tmp_path,
        sid,
        [
            tool_stream(
                [("call_sh", "shell", {"command": "echo hi > confirmed_bg.txt", "timeout_s": 30})]
            ),
            text_stream("确认后跑了"),
            text_stream("先到这里"),
        ],
        approver=approver,
        settings_permission=PermissionMode.ALLOW,
    )
    assert report.disposition is not RoundDisposition.BLOCK
    assert len(approver.requests) == 1
    assert approver.requests[0].tool == "shell"
    assert approver.requests[0].must_confirm is True
    assert (tmp_path / "confirmed_bg.txt").exists()
    asked = [e for e in events if e.type is SessionEventType.APPROVAL_ASKED]
    assert len(asked) == 1
    assert asked[0].data.get("must_confirm") is True


async def test_foreground_allow_still_runs_shell_without_approval(tmp_path: Path) -> None:
    """守卫只针对后台无人值守轮次：用户前台明确 ALLOW 时 shell 仍按 ALLOW 执行。"""
    runtime, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("c1", "shell", {"command": "echo hi > fg_shell.txt", "timeout_s": 30})]),
            text_stream("跑完了"),
        ],
        permission=PermissionMode.ALLOW,
    )
    try:
        log = await runtime.new_session(title="fg-exec")
        agent = runtime.agent(log)
        agent.send("跑命令")
        await agent.run_turn()
        assert (tmp_path / "fg_shell.txt").exists()
        assert _result_codes(log.events).get("c1") != str(ErrorCode.TOOL_DENIED)
    finally:
        await runtime.close()
