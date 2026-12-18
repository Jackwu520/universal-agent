"""Context 2.0 任务终态经验投递契约测试。

任务书 §5 要求：正式任务核验通过或用户明确结束轻量任务后，按配置把可复用经验送入既有
Experience 候选流程；取消任务直接释放，不默认提炼。这里守住：

1. 终态材料包含任务记录与可引用原始事件 seq，并交给既有 `ExtractHook.spawn`（只写候选）；
2. `ask` 模式只记日志不发起提炼；`off` / 未装配 Watcher 时什么都不做；
3. 同一任务终态指纹不重复提炼。
"""

from __future__ import annotations

from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.context.experience.watch import ExtractHook, ExtractTask
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentConfig
from universal_agent.extensions.capabilities.tools.definitions import build_default_tools
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="test-model")


async def _agent(tmp_path: Path) -> Agent:
    clock = FrozenClock()
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))
    fake = FakeLlm([text_stream("好的")])  # type: ignore[arg-type]
    llm = LlmRegistry()
    llm.register(fake, name="fake", make_default=SELECTION)
    registry = ToolRegistry()
    registry.extend(build_default_tools(LocalExecution(Workspace(tmp_path))))
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=clock)
    return Agent(
        log=log,
        llm=llm,
        executor=executor,
        selection=SELECTION,
        clock=clock,
        config=AgentConfig(
            max_chars=16_000,
            retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
            context_2_0=True,
        ),
    )


class _SpawnSpy:
    def __init__(self) -> None:
        self.tasks: list[ExtractTask] = []

    async def __call__(self, task: ExtractTask, cancel: CancelToken) -> object:
        self.tasks.append(task)
        return {"saved": True}


async def test_task_end_delivers_records_and_citable_seqs_to_existing_spawn(
    tmp_path: Path,
) -> None:
    agent = await _agent(tmp_path)
    spy = _SpawnSpy()
    agent._services["experience_extract"] = ExtractHook(
        mode="allow", spawn=spy, cancel=CancelToken()
    )
    agent._bind_watcher()
    agent.send("金额必须使用整数分，禁止浮点存储。")
    result = await agent.run_turn()
    assert result is not None
    snap = agent.task_memory.snapshot
    task_id = agent.task_memory.current_task_id
    assert task_id is not None

    assert agent._deliver_task_experience(
        snapshot=snap,
        task_id=task_id,
        origin="lightweight",
        reason="user_ended_lightweight",
        turn=1,
    )
    assert agent._watcher is not None
    await agent._watcher.wait_idle()
    assert len(spy.tasks) == 1
    task = spy.tasks[0]
    assert task.kind == "task_completed"
    assert task.span is not None and task.span >= 0
    assert "金额必须使用整数分" in task.prompt
    assert "constraint" in task.prompt
    assert "可引用的 seq" in task.prompt
    user_event = next(e for e in agent._log.events if e.type.value == "user/message")
    assert str(user_event.seq) in task.prompt

    # 同一任务在同一轮重复调用不重复提炼（去重）。
    assert not agent._deliver_task_experience(
        snapshot=snap,
        task_id=task_id,
        origin="lightweight",
        reason="user_ended_lightweight",
        turn=1,
    )
    await agent._watcher.wait_idle()
    assert len(spy.tasks) == 1
    await agent.aclose_watcher()


async def test_task_end_ask_mode_only_logs_and_never_spawns(tmp_path: Path) -> None:
    agent = await _agent(tmp_path)
    spy = _SpawnSpy()
    agent._services["experience_extract"] = ExtractHook(mode="ask", spawn=spy, cancel=CancelToken())
    agent._bind_watcher()
    agent.send("金额必须使用整数分。")
    await agent.run_turn()
    snap = agent.task_memory.snapshot
    task_id = agent.task_memory.current_task_id
    assert task_id is not None
    assert not agent._deliver_task_experience(
        snapshot=snap,
        task_id=task_id,
        origin="lightweight",
        reason="user_ended_lightweight",
        turn=1,
    )
    assert spy.tasks == []
    await agent.aclose_watcher()


async def test_task_end_without_watcher_is_noop(tmp_path: Path) -> None:
    agent = await _agent(tmp_path)
    agent.send("金额必须使用整数分。")
    await agent.run_turn()
    snap = agent.task_memory.snapshot
    task_id = agent.task_memory.current_task_id
    assert task_id is not None
    assert not agent._deliver_task_experience(
        snapshot=snap, task_id=task_id, origin="lightweight", reason="goal_verified", turn=1
    )
