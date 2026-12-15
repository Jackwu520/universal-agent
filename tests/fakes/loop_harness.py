"""Agent Loop 测试用的共享装配（原 `integration/test_agent_loop.py` 的 `Harness`）。

放在 `tests/fakes/` 而不是某个测试桶里：`unit/test_goal.py`、`unit/test_todo.py`、
`integration/test_internal_instruction.py` 等都要用这一套装配。留在桶内会形成
"unit 依赖 integration"的跨桶 import，单独跑一个桶就 `ModuleNotFoundError`
（之前靠 pytest 按目录名字典序收集碰巧成立）。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from fakes.fake_llm import FakeLlm
from universal_agent.agent.context.session.events import SessionEventType
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.prompting.prompt import ContextSource
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentConfig
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.definitions import build_default_tools
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import DangerLevel, PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="test-model")
START = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


class EchoArgs(BaseModel):
    text: str


class Harness:
    def __init__(self, tmp_path: Path, script: Sequence[Any], *, mode: PermissionMode) -> None:
        self.tmp_path = tmp_path
        self.script = script
        self.mode = mode
        self.calls: list[str] = []
        self.events: list[tuple[str, Any]] = []

    async def build(
        self, *, max_steps: int = 8, sources: Sequence[ContextSource] = ()
    ) -> tuple[Agent, FakeLlm, SessionLog]:
        clock = FrozenClock(start=START)
        store = JsonlStore(self.tmp_path / "sessions")
        log = await SessionLog.create(
            store, clock, session_id=new_session_id(), cwd=str(self.tmp_path)
        )
        fake = FakeLlm(self.script)
        llm = LlmRegistry()
        llm.register(fake, name="fake", make_default=SELECTION)

        execution = LocalExecution(Workspace(self.tmp_path))
        registry = ToolRegistry()
        registry.extend(build_default_tools(execution))
        registry.register(
            ToolDefinition(
                name="echo",
                description="echo text back",
                args_model=EchoArgs,
                handler=self._echo,
                danger=DangerLevel.READ,
                concurrency_safe=True,
            )
        )
        executor = ToolExecutor(registry, Policy(mode=self.mode), clock=clock)
        bus = TypedEventBus()
        bus.on_any(self._record)
        agent = Agent(
            log=log,
            llm=llm,
            executor=executor,
            bus=bus,
            selection=SELECTION,
            clock=clock,
            config=AgentConfig(max_steps=max_steps, retry=_no_retry()),
            services={"execution": execution},
            sources=sources,
        )
        return agent, fake, log

    async def _echo(self, ctx: ToolContext, args: EchoArgs) -> ToolOutcome:
        self.calls.append(args.text)
        return ToolOutcome(content=args.text)

    async def _record(self, payload: Any) -> None:
        self.events.append((type(payload).__name__, payload))


def _no_retry() -> Any:
    from universal_agent.agent.intelligence.routing.retry import RetryPolicy

    return RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0)


def types_of(log: SessionLog) -> list[SessionEventType]:
    """事件序列，**滤掉 system/message**。

    下面这些测试断言的是 turn/step/工具机的事件顺序。system 的入院时机由
    `test_system_prompt_is_admitted_once_per_session` 与
    `test_request_and_log_agree_on_the_system_prompt` 单独盯着——
    混进每个序列断言里，只会让改一处 prompt 就要改十处期望值。
    """
    return [
        event.type
        for event in log.events
        if event.type
        not in (SessionEventType.SESSION_CREATED, SessionEventType.SYSTEM_MESSAGE)
    ]
