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


def _settings(tmp_path: Path, *, permission: PermissionMode = PermissionMode.ASK) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=permission,
    )


async def _runtime(
    tmp_path: Path, script: list[object], *, permission: PermissionMode = PermissionMode.ASK
) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(_settings(tmp_path, permission=permission), llm=registry)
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
):
    runtime, fake = await _runtime(tmp_path, script, permission=settings_permission)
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
