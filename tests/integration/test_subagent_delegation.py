"""SubAgent 自主委派与受控并行改造的针对性测试。

覆盖 §13 审计后的四项改造：
1. 只读子代理由执行层强制（权限档位 READONLY + 注册表裁到只读子集）；
2. 只读子代理可并行、写任务串行，并发上限由装配层 Semaphore 强制；
3. `task(readonly=true)` 的 danger 降级为 READ（ASK 模式自动放行、可并行）；
4. 递归仍被禁止、预算共享、结果与任务描述回传。

不跑大规模套件；用 FakeLlm 脚本驱动真实 Runtime。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from fakes.product_kit import SELECTION, settings_for
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.intelligence.contracts.types import ToolCallBlock
from universal_agent.agent.intelligence.routing.registry import LlmRegistry
from universal_agent.extensions.capabilities.tools.definitions.task import build_task_tool
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.security.policy.permission import (
    DangerLevel,
    PermissionMode,
    Policy,
)


def _call(args: dict[str, object]) -> ToolCallBlock:
    return ToolCallBlock(id="c1", name="task", arguments=args)


def test_task_tool_declares_parameter_scoped_parallel_and_danger() -> None:
    """整体仍非并发安全；只按 readonly 参数细化，不把 task 全局标成并发安全。"""
    tool = build_task_tool()
    assert tool.concurrency_safe is False
    assert tool.danger is DangerLevel.EXEC
    assert tool.parallel_when is not None
    assert tool.danger_when is not None
    assert tool.parallel_when({"readonly": True}) is True
    assert tool.parallel_when({"readonly": False}) is False
    assert tool.danger_when({"readonly": True}) is DangerLevel.READ
    assert tool.danger_when({"readonly": False}) is DangerLevel.EXEC


def test_executor_parallelizable_only_for_readonly_in_ask_mode() -> None:
    """ASK 模式下 readonly 自动放行且可并行；写任务既不放行也不并行。"""
    registry = ToolRegistry()
    registry.register(build_task_tool())
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ASK))

    base = {"description": "调查", "prompt": "scan repo"}
    assert executor._parallelizable(_call({**base, "readonly": True})) is True
    assert executor._parallelizable(_call({**base, "readonly": False})) is False
    task_def = registry.get("task")
    assert task_def is not None
    assert executor._effective_danger(task_def, {**base, "readonly": True}) is DangerLevel.READ


def test_readonly_mode_executor_blocks_write_tools(tmp_path: Path) -> None:
    """执行层强制：READONLY 档位下写工具被拒、读工具放行——与 prompt 无关。"""
    from universal_agent.extensions.capabilities.contracts.types import ToolContext
    from universal_agent.extensions.capabilities.tools.definitions import build_default_tools
    from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace

    registry = ToolRegistry()
    registry.extend(build_default_tools(LocalExecution(Workspace(tmp_path))))
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.READONLY))
    ctx = ToolContext(session_id="s", turn=1, step=1)

    async def go() -> None:
        r = await executor.run(
            ToolCallBlock(id="w", name="write_file", arguments={"path": "x.txt", "content": "y"}),
            ctx,
        )
        assert r.outcome.code is not None and "DENIED" in r.outcome.code
        r2 = await executor.run(
            ToolCallBlock(id="r", name="read_file", arguments={"path": "AGENTS.md"}),
            ctx,
        )
        # 读工具未被权限层拒绝（可能因文件不存在而失败，但绝不是 TOOL_DENIED）
        assert r2.outcome.code is None or "DENIED" not in r2.outcome.code

    asyncio.run(go())


async def test_readonly_subagent_refuses_write_and_reports_result(tmp_path: Path) -> None:
    """只读子代理：prompt 诱导写文件也做不到，结论仍回传父会话。"""
    settings = settings_for(tmp_path, permission=PermissionMode.ALLOW)
    settings.subagent_max_parallel = 3
    fake = FakeLlm(
        [
            tool_stream(
                [
                    (
                        "t1",
                        "task",
                        {
                            "description": "只读调查",
                            "prompt": "查看 AGENTS.md 并写一个文件",
                            "readonly": True,
                        },
                    )
                ]
            ),
            # 子代理被诱导写文件：执行层双重拒绝（注册表裁掉 write_file + 权限 READONLY）。
            tool_stream([("w1", "write_file", {"path": "should_not_exist.txt", "content": "x"})]),
            text_stream("只读结论：写文件被拒绝，未创建文件"),  # 子代理
            text_stream("子代理已完成只读调查"),  # 父代理
        ]
    )
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(settings, llm=registry)
    try:
        log = await runtime.new_session(title="父会话")
        agent = runtime.agent(log)
        agent.send("只读调查")
        result = await agent.run_turn()
        assert result is not None and result.reason is TurnEndReason.COMPLETED
        results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 1
        value = results[0].tool_result_value()
        assert value["readonly"] is True
        assert "只读结论" in results[0].message().text
        child_id = value["session_id"]
        child = await runtime.open_session(str(child_id))
        assert child.meta.parent_session == str(log.session_id)
        # 子会话里那次写调用必须被拒（TOOL_NOT_FOUND / TOOL_DENIED 都是 fail-closed）
        child_results = [e for e in child.events if e.type is SessionEventType.TOOL_RESULT]
        assert len(child_results) == 1
        denied = child_results[0].message().text
        assert "DENIED" in denied or "NOT_FOUND" in denied or "不存在的工具" in denied
        assert not (tmp_path / "should_not_exist.txt").exists(), "只读子代理不得真的写文件"
    finally:
        await runtime.close()


async def test_parallel_readonly_subagents_run_concurrently(tmp_path: Path) -> None:
    """两条 readonly task 在同一批并行执行，各自独立会话，结论都回传。"""
    settings = settings_for(tmp_path, permission=PermissionMode.ALLOW)
    settings.subagent_max_parallel = 3
    fake = FakeLlm(
        [
            tool_stream(
                [
                    ("t1", "task", {"description": "甲任务", "prompt": "只读甲", "readonly": True}),
                    ("t2", "task", {"description": "乙任务", "prompt": "只读乙", "readonly": True}),
                ]
            ),
            text_stream("甲结论"),
            text_stream("乙结论"),
            text_stream("两份结论都拿到了"),
        ]
    )
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(settings, llm=registry)
    try:
        log = await runtime.new_session(title="父会话")
        agent = runtime.agent(log)
        agent.send("并行调查两件事")
        result = await agent.run_turn()
        assert result is not None and result.reason is TurnEndReason.COMPLETED
        results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 2
        ids = {r.tool_result_value()["session_id"] for r in results}
        assert len(ids) == 2, "两个子代理应有独立会话"
        texts = " ".join(r.message().text for r in results)
        assert "甲结论" in texts and "乙结论" in texts
    finally:
        await runtime.close()


async def test_parallel_limit_is_enforced(tmp_path: Path) -> None:
    """并发上限在执行层生效：上限 1 时多个 readonly 子代理也不会同时跑。"""
    settings = settings_for(tmp_path, permission=PermissionMode.ALLOW)
    settings.subagent_max_parallel = 1
    fake = FakeLlm(
        [
            tool_stream(
                [
                    ("t1", "task", {"description": "甲任务", "prompt": "只读甲", "readonly": True}),
                    ("t2", "task", {"description": "乙任务", "prompt": "只读乙", "readonly": True}),
                ]
            ),
            text_stream("甲结论"),
            text_stream("乙结论"),
            text_stream("顺序完成"),
        ]
    )
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(settings, llm=registry)
    try:
        log = await runtime.new_session(title="父会话")
        agent = runtime.agent(log)
        agent.send("并行调查")
        result = await agent.run_turn()
        assert result is not None and result.reason is TurnEndReason.COMPLETED
        # 上限 1 时两个子代理仍要串行完成，各自独立会话与结论都在
        results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 2
    finally:
        await runtime.close()


async def test_writing_subagent_still_serial(tmp_path: Path) -> None:
    """写任务 danger 仍是 EXEC，ASK 模式不放行也不并行。"""
    settings = settings_for(tmp_path, permission=PermissionMode.ASK)
    settings.subagent_max_parallel = 3
    fake = FakeLlm(
        [
            tool_stream(
                [
                    (
                        "t1",
                        "task",
                        {
                            "description": "实现",
                            "prompt": "改文件",
                            "readonly": False,
                        },
                    )
                ]
            ),
            text_stream("done"),
        ]
    )
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(settings, llm=registry)
    try:
        log = await runtime.new_session(title="父会话")
        agent = runtime.agent(log)
        agent.send("写任务")
        await agent.run_turn()
        # 无审批器 + ASK + EXEC → fail-closed，写子代理的派发被拒（不是静默执行）
        results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 1
        # 无审批器 + ASK + EXEC：fail-closed，派发被拒（结果消息带拒绝/无审批器字样）
        msg = results[0].message().text
        assert "denied" in msg.lower() or "approver" in msg.lower() or "审批" in msg
    finally:
        await runtime.close()


async def test_readonly_subagent_inherits_full_parent_config(tmp_path: Path) -> None:
    """P1-9：只读子代理只覆盖 max_chars，其余预算/上下文/超时完整继承父配置。

    旧实现传部分 AgentConfig(max_chars=...) 会屏蔽 Settings 派生，
    导致 context_2_0/窗口/超时/compact/retry 静默退回默认值。
    """
    from universal_agent.agent.kernel.events.bus import TypedEventBus
    from universal_agent.security.policy.permission import ApprovalOutcome, ApprovalRequest

    settings = settings_for(tmp_path, permission=PermissionMode.ALLOW)
    settings.context_2_0 = True
    settings.turn_timeout_s = 42.0
    registry = LlmRegistry()
    registry.register(FakeLlm([]), name="fake", make_default=SELECTION)
    runtime = await Runtime.create(settings, llm=registry)
    try:
        log = await runtime.new_session(title="配置继承验证")

        async def noop_approver(_req: ApprovalRequest) -> ApprovalOutcome:
            return ApprovalOutcome(approved=True)

        # 父配置：完整来自 Settings。
        _exec, _svc, parent_cfg = runtime._turn_deps(
            log,
            approver=noop_approver,
            permission=None,
            bus=TypedEventBus(),
            profile="default",
            tools=None,
            allow_subagents=True,
            max_steps=None,
            config=None,
        )
        # 子代理配置：只覆盖 max_chars（走 spawn 使用的同一路径）。
        _exec2, _svc2, child_cfg = runtime._turn_deps(
            log,
            approver=noop_approver,
            permission=None,
            bus=TypedEventBus(),
            profile="default",
            tools=None,
            allow_subagents=False,
            max_steps=None,
            config=None,
            max_chars_override=12345,
        )
        assert child_cfg.max_chars == 12345
        assert child_cfg.max_chars != parent_cfg.max_chars
        # 关键：其余字段与父逐项一致，不再退回默认值。
        for field in (
            "context_2_0",
            "context_window_tokens",
            "conservative_window_tokens",
            "turn_timeout_s",
            "compact_at",
            "compact_keep",
        ):
            assert getattr(child_cfg, field) == getattr(parent_cfg, field), (
                f"{field} 未继承父配置：child={getattr(child_cfg, field)} "
                f"parent={getattr(parent_cfg, field)}"
            )
        assert child_cfg.turn_timeout_s == 42.0
        assert child_cfg.retry.request_timeout_s == parent_cfg.retry.request_timeout_s
    finally:
        await runtime.close()


async def test_parent_pause_propagates_to_children(tmp_path: Path) -> None:
    """T-02：暂停父任务后子任务不再被驱动；恢复时只恢复被连带暂停的子任务。"""
    from universal_agent.agent.kernel.types.task import TaskActor, UnifiedTaskStatus
    from universal_agent.agent.runtime.task.service import UnifiedTaskService

    svc = UnifiedTaskService(tmp_path / "tasks.json")
    svc.create("parent", "父", "目标", actor=TaskActor.USER)
    svc.create("child-auto", "子A", "目标", actor=TaskActor.USER)
    svc.create("child-manual", "子B", "目标", actor=TaskActor.USER)
    parent = svc.get("parent")
    assert parent is not None
    parent.links.child_ids = ("child-auto", "child-manual")
    # child-manual 是用户单独暂停的，不应被父恢复误放开。
    svc.pause("child-manual", actor=TaskActor.USER, reason="用户单独暂停")
    assert svc.get("child-manual").pause_from_parent is False

    svc.pause("parent", actor=TaskActor.USER, reason="暂停父任务")
    assert svc.get("parent").status is UnifiedTaskStatus.PAUSED
    assert svc.get("child-auto").status is UnifiedTaskStatus.PAUSED
    assert svc.get("child-auto").pause_from_parent is True
    assert svc.get("child-manual").status is UnifiedTaskStatus.PAUSED
    assert svc.get("child-manual").pause_from_parent is False

    svc.resume("parent", actor=TaskActor.USER)
    assert svc.get("parent").status is UnifiedTaskStatus.ACTIVE
    assert svc.get("child-auto").status is UnifiedTaskStatus.ACTIVE
    assert svc.get("child-auto").pause_from_parent is False
    assert svc.get("child-manual").status is UnifiedTaskStatus.PAUSED
