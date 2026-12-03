"""装配层：把各层实例拼成一个能对话的 Agent。

这是**唯一**允许知道全部层的地方。上层（CLI / HTTP）只跟 `Runtime` 打交道，
所以换 UI 不需要改装配，装配改了也不需要改 UI。

`Runtime` 不做两件事，刻意的：

- **不拥有对话状态**：状态在 `SessionLog` 里。Runtime 可以被重建（进程重启），会话不会丢。
- **不缓存 Agent**：一个 session 可以同时被两个 Agent 打开吗？不行。所以 `agent()` 每次
  都基于同一个 `SessionLog` 实例构造，调用方负责"一个 session 只跑一个 turn"。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx

from universal_agent.execution.local import LocalExecution, Workspace
from universal_agent.extensions.connector import HttpConnector, load_connector
from universal_agent.extensions.skill import SkillRegistry, SkillSource
from universal_agent.kernel.clock import Clock, SystemClock
from universal_agent.kernel.events import TypedEventBus
from universal_agent.kernel.ids import SessionId, new_session_id
from universal_agent.llm.registry import LlmRegistry
from universal_agent.memory.store import MemorySource, MemoryStore, build_memory_tools
from universal_agent.policy.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    Approver,
    PermissionMode,
    Policy,
)
from universal_agent.product.config import Settings
from universal_agent.runtime.agent import Agent, AgentConfig
from universal_agent.runtime.prompt import ContextSource
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore, SessionMeta
from universal_agent.tools.builtin import build_default_tools
from universal_agent.tools.executor import ToolExecutor
from universal_agent.tools.registry import ToolRegistry


class Runtime:
    def __init__(
        self,
        settings: Settings,
        *,
        llm: LlmRegistry,
        store: JsonlStore,
        tools: ToolRegistry,
        skills: SkillRegistry,
        memory: MemoryStore,
        execution: LocalExecution,
        clock: Clock | None = None,
        connectors: Sequence[HttpConnector] = (),
    ) -> None:
        self.settings = settings
        self.llm = llm
        self.store = store
        self.tools = tools
        self.skills = skills
        self.memory = memory
        self.execution = execution
        self.clock = clock or SystemClock()
        self._connectors = list(connectors)

    # —— 装配 ——

    @classmethod
    async def create(
        cls,
        settings: Settings,
        *,
        llm: LlmRegistry | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
    ) -> Runtime:
        # `llm` 注入点：测试用假 provider，生产用环境变量装配。
        registry = llm or LlmRegistry.from_env(settings.llm, transport=transport)
        workspace = Workspace(settings.workspace)
        execution = LocalExecution(workspace)

        memory = MemoryStore(settings.memory_file)
        tools = ToolRegistry()
        tools.extend(build_default_tools(execution))
        tools.extend(build_memory_tools(memory))

        connectors: list[HttpConnector] = []
        for raw in _load_connectors(settings.connectors_file):
            connector = load_connector(raw)
            connectors.append(connector)
            tools.extend(connector.tools())

        skills = SkillRegistry.load_dir(settings.skills_dir)
        return cls(
            settings,
            llm=registry,
            store=JsonlStore(settings.session_dir),
            tools=tools,
            skills=skills,
            memory=memory,
            execution=execution,
            clock=clock,
            connectors=connectors,
        )

    # —— 会话 ——

    async def new_session(
        self, *, title: str | None = None, cwd: str | Path | None = None
    ) -> SessionLog:
        return await SessionLog.create(
            self.store,
            self.clock,
            session_id=new_session_id(self.clock.now()),
            title=title,
            cwd=str(cwd or self.settings.workspace),
        )

    async def open_session(self, session_id: str) -> SessionLog:
        return await SessionLog.load(self.store, self.clock, SessionId(session_id))

    async def list_sessions(self) -> list[SessionMeta]:
        metas = await self.store.list_meta()
        return sorted(metas, key=lambda meta: meta.created, reverse=True)

    def agent(
        self,
        log: SessionLog,
        *,
        approver: Approver | None = None,
        permission: PermissionMode | None = None,
        bus: TypedEventBus | None = None,
        sources: Sequence[ContextSource] = (),
        config: AgentConfig | None = None,
    ) -> Agent:
        async def on_ask(request: ApprovalRequest) -> None:
            log.approval_asked(
                request.tool_call_id,
                request.tool,
                str(request.danger),
                request.reason,
                request.arguments,
            )

        async def on_decided(request: ApprovalRequest, outcome: ApprovalOutcome) -> None:
            log.approval_decided(
                request.tool_call_id, approved=outcome.approved, note=outcome.note
            )

        executor = ToolExecutor(
            self.tools,
            Policy(mode=permission or self.settings.permission),
            approver=approver,
            approval_timeout_s=self.settings.approval_timeout_s,
            clock=self.clock,
            on_ask=on_ask,
            on_decided=on_decided,
        )
        return Agent(
            log=log,
            llm=self.llm,
            executor=executor,
            bus=bus,
            sources=[SkillSource(self.skills), MemorySource(self.memory), *sources],
            services={"execution": self.execution, "memory": self.memory, "skills": self.skills},
            clock=self.clock,
            config=config
            or AgentConfig(
                max_steps=self.settings.max_steps, max_chars=self.settings.max_prompt_chars
            ),
        )

    async def close(self) -> None:
        for connector in self._connectors:
            await connector.aclose()
        await self.llm.aclose()
        await self.store.close()


def _load_connectors(path: Path | None) -> list[dict[str, Any]]:
    if path is None or not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("connectors", [])
    if not isinstance(data, list):
        raise ValueError(f"connectors file must contain a list: {path}")
    return [item for item in data if isinstance(item, dict)]
