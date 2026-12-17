"""UA-2 认知专项：02/04/05/06 扩展协同与边界回归。

覆盖任务书尚未被修复集 8..10 用例覆盖的行为：
- 02：显式 read_file 每次都按当前磁盘/权限真实读取（外部修改、删除、分页均可见），
  不复用“已读过”提示替代结果；
- 04：任务结束后释放运行时工具集合与渲染缓存，新任务不注入旧约束，原始事件仍留存可查；
- 05：跨类发现、空结果、发现后权限撤销、任务切换清理已加载工具、同名冲突不越权；
- 06：ContextSource 关闭/替换/异常保护、权威记忆来源异常时明确报不可用而不静默换源。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.memory.providers.store import MemorySource
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.prompting.prompt import ContextSource, SourceBlock
from universal_agent.agent.intelligence.routing.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentConfig
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.definitions import build_default_tools
from universal_agent.extensions.capabilities.tools.definitions.task_memory import (
    build_task_memory_tools,
)
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import (
    ToolNameError,
    ToolRegistry,
)
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import DangerLevel, PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="test-model")


class _EchoArgs(BaseModel):
    value: str = "x"


class _CustomSource(ContextSource):
    def __init__(
        self,
        name: str,
        *,
        body: str | None = None,
        error: Exception | None = None,
        block_tools: set[str] | None = None,
    ) -> None:
        self.name = name
        self.body = body
        self.error = error
        self.block_tools = block_tools or set()
        self.seen: list[str] = []

    def observe(self, text: str) -> None:
        self.seen.append(text)

    def contribute(self) -> SourceBlock | None:
        if self.error is not None:
            raise self.error
        if self.body is None:
            return None
        return SourceBlock(title=self.name, body=self.body)

    def filter_tools(self, available: list[str]) -> list[str]:
        return [name for name in available if name not in self.block_tools]


class _FailingMemoryStore:
    """权威长期记忆后端故障替身：读取即抛错，不提供任何备用数据源。"""

    def rules(self, **_: Any) -> list[Any]:
        raise RuntimeError("memory backend unavailable")


def _register_synth(
    registry: ToolRegistry,
    name: str,
    *,
    category: str,
    description: str,
    danger: DangerLevel = DangerLevel.READ,
    priority: int = 80,
) -> None:
    async def handler(_ctx: ToolContext, args: _EchoArgs) -> ToolOutcome:
        return ToolOutcome(content=f"ran {name}:{args.value}", value={"ok": True})

    registry.register(
        ToolDefinition(
            name=name,
            description=description,
            args_model=_EchoArgs,
            handler=handler,
            danger=danger,
            category=category,
            priority=priority,
        )
    )


async def _build(
    tmp_path: Path,
    script: list[object],
    *,
    tools: list[tuple[str, str, str]] | None = None,
    sources: tuple[ContextSource, ...] = (),
    permission: PermissionMode = PermissionMode.ALLOW,
    **overrides: object,
) -> tuple[Agent, FakeLlm, SessionLog]:
    clock = FrozenClock()
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))
    await log.flush(durable=True)
    fake = FakeLlm(script)  # type: ignore[arg-type]
    llm = LlmRegistry()
    llm.register(fake, name="fake", make_default=SELECTION)
    execution = LocalExecution(Workspace(tmp_path))
    registry = ToolRegistry()
    registry.extend(build_default_tools(execution))
    registry.extend(build_task_memory_tools())
    for name, category, description in tools or []:
        _register_synth(registry, name, category=category, description=description)
    executor = ToolExecutor(registry, Policy(mode=permission), clock=clock)
    kwargs: dict[str, object] = {
        "max_chars": 16_000,
        "retry": RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
        "compaction": True,
        "compact_at": 0.6,
        "compact_keep": 0.35,
        "context_2_0": True,
        "tool_discovery": True,
        "tool_discovery_threshold": 20,
    }
    kwargs.update(overrides)
    agent = Agent(
        log=log,
        llm=llm,
        executor=executor,
        selection=SELECTION,
        clock=clock,
        config=AgentConfig(**kwargs),  # type: ignore[arg-type]
        sources=sources,
    )
    return agent, fake, log


def _tool_names(request: object) -> list[str]:
    names: list[str] = []
    for item in getattr(request, "tools", None) or []:
        name = getattr(item, "name", None)
        if name is None and isinstance(item, dict):
            name = item.get("name")
        if name:
            names.append(str(name))
    return names


def _results(log: SessionLog, call_id: str) -> list[Any]:
    return [
        e
        for e in log.events
        if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == call_id
    ]


async def test_tool_discovery_cross_category_empty_and_permission_revocation(
    tmp_path: Path,
) -> None:
    tools = [
        ("db_query", "database", "查询 SQLite 账本数据库"),
        ("mesh_render", "media", "渲染三维网格模型"),
        ("tax_export", "finance", "导出税务汇总报表"),
    ] + [(f"synth_{i:02d}", "synthetic", f"合成工具 {i}") for i in range(30)]
    blocker = _CustomSource("revoker", body="能力可见性测试来源")
    agent, fake, log = await _build(
        tmp_path,
        [
            tool_stream([("c1", "tool_search", {"query": "database", "limit": 5})]),
            tool_stream([("c2", "tool_search", {"query": "完全不存在的关键词", "limit": 5})]),
            tool_stream([("c3", "tool_load", {"names": ["db_query"]})]),
            # 发现后撤权：来源把 db_query 从允许声明集合移除，再次加载/调用必须拒绝。
            tool_stream([("c4", "db_query", {"value": "attempt"})]),
            text_stream("结束"),
        ],
        tools=tools,
        sources=(blocker,),
        max_steps=8,
    )
    # 跨类别发现：query 不限于合成类别，仍能按注册元数据命中 database 类别。
    agent.send("请查询数据库账本。")
    result = await agent.run_turn()
    assert result is not None and result.reason is TurnEndReason.COMPLETED
    first_names = _tool_names(fake.requests[0])
    assert "db_query" not in first_names and "tool_search" in first_names
    assert "db_query" in fake.requests[0].messages[0].text  # 目录含简短描述

    hit = _results(log, "c1")
    assert hit and "db_query" in hit[0].message().text and "database" in hit[0].message().text
    empty = _results(log, "c2")
    assert (
        empty and "没有找到" in empty[0].message().text and "可发现能力" in empty[0].message().text
    )
    assert """['db_query']""" not in empty[0].message().text

    # 第二次请求前撤销 db_query 的声明权限，之后 tool_load 与请求定义都不再包含它。
    blocker.block_tools.add("db_query")
    denied = agent._tool_load(names=["db_query"])
    assert denied["is_error"] is True
    assert agent._tool_specs_by_names().count("db_query") == 0
    loaded_names = _tool_names(fake.requests[2])
    assert "db_query" not in loaded_names


async def test_tool_discovery_task_switch_clears_loaded_tools_and_same_name_conflict(
    tmp_path: Path,
) -> None:
    tools = [(f"synth_{i:02d}", "synthetic", f"合成工具 {i}") for i in range(30)]
    agent, fake, log = await _build(
        tmp_path,
        [
            tool_stream([("c1", "tool_load", {"names": ["synth_05"]})]),
            text_stream("第一件事完成"),
            text_stream("新任务完成"),
        ],
        tools=tools,
        max_steps=4,
    )
    agent.send("第一件事：先用 synth_05。")
    first = await agent.run_turn()
    assert first is not None and first.reason is TurnEndReason.COMPLETED
    assert "synth_05" in agent._loaded_tools
    assert "synth_05" in _tool_names(fake.requests[1])

    # 第二个请求后出现新任务边界：已加载工具集合与任务渲染缓存必须清空。
    agent.send("新任务：请只回答一句完成。")
    second = await agent.run_turn()
    assert second is not None and second.reason is TurnEndReason.COMPLETED
    assert agent._loaded_tools == set()
    after_switch = _tool_names(fake.requests[-1])
    assert "synth_05" not in after_switch
    assert "tool_search" in after_switch and "tool_load" in after_switch

    # 同名冲突：重复注册同名工具不会产生第二条可加载定义，load 仍只返回一个名字。
    before = len(agent._executor.registry.catalog())
    with pytest.raises(ToolNameError):
        agent._executor.registry.register(
            ToolDefinition(
                name="synth_05",
                description="重复定义",
                args_model=_EchoArgs,
                handler=lambda _ctx, args: None,  # type: ignore[arg-type,return-value]
                category="duplicate",
            )
        )
    assert len(agent._executor.registry.catalog()) == before
    outcome = agent._tool_load(names=["synth_05"])
    assert outcome["is_error"] is False
    assert outcome["value"]["loaded"] == ["synth_05"]
    del log


async def test_revoked_tool_never_executes_and_policy_still_gates_calls(tmp_path: Path) -> None:
    tools = [
        ("db_query", "database", "查询 SQLite 账本数据库"),
        ("synth_00", "synthetic", "合成工具 00"),
    ] + [(f"synth_{i:02d}", "synthetic", f"合成工具 {i}") for i in range(1, 30)]
    blocker = _CustomSource("revoker", body="能力可见性测试来源")
    agent, fake, log = await _build(
        tmp_path / "revoke",
        [
            tool_stream([("c1", "tool_load", {"names": ["db_query"]})]),
            text_stream("已加载"),
            tool_stream(
                [
                    ("c2", "db_query", {"value": "attempt"}),
                    ("c3", "synth_00", {"value": "ok"}),
                ]
            ),
            text_stream("结束"),
        ],
        tools=tools,
        sources=(blocker,),
        max_steps=8,
    )
    agent.send("加载 db_query 并执行。")
    first = await agent.run_turn()
    assert first is not None and first.reason is TurnEndReason.COMPLETED
    assert "db_query" in agent._loaded_tools

    # 发现后撤权：即使模型继续发出同名调用，也不得进入执行器；其他工具照常执行。
    blocker.block_tools.add("db_query")
    agent.send("再尝试执行 db_query 与 synth_00。")
    second = await agent.run_turn()
    assert second is not None and second.reason is TurnEndReason.COMPLETED
    assert "db_query" not in _tool_names(fake.requests[-1])
    revoked = _results(log, "c2")
    assert revoked and "TOOL_DENIED" in revoked[0].message().text
    assert "未执行" in revoked[0].message().text and "ran db_query" not in revoked[0].message().text
    allowed = _results(log, "c3")
    assert allowed and "ran synth_00:ok" in allowed[0].message().text

    # 未授权执行仍走现有 Policy：DENY 档位下即使已加载且已声明，也不会执行处理器。
    denied_agent, _fake2, log2 = await _build(
        tmp_path / "deny",
        [tool_stream([("d1", "synth_05", {"value": "x"})]), text_stream("结束")],
        tools=[(f"synth_{i:02d}", "synthetic", f"合成工具 {i}") for i in range(30)],
        permission=PermissionMode.DENY,
        max_steps=4,
    )
    assert denied_agent._tool_load(names=["synth_05"])["is_error"] is False
    denied_agent.send("执行 synth_05。")
    denied_result = await denied_agent.run_turn()
    assert denied_result is not None and denied_result.reason is TurnEndReason.COMPLETED
    denied = _results(log2, "d1")
    assert denied and "TOOL_DENIED" in denied[0].message().text
    assert "mode=deny" in denied[0].message().text
    assert "ran synth_05" not in denied[0].message().text


async def test_explicit_read_file_reads_current_state_every_time(tmp_path: Path) -> None:
    target = tmp_path / "ledger.py"
    target.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    agent, _fake, log = await _build(
        tmp_path,
        [
            tool_stream([("r1", "read_file", {"path": "ledger.py", "offset": 1, "limit": 2})]),
            text_stream("第一轮完成"),
            tool_stream([("r2", "read_file", {"path": "ledger.py"})]),
            text_stream("第二轮完成"),
        ],
        max_steps=6,
    )
    agent.send("读取 ledger.py。")
    first = await agent.run_turn()
    assert first is not None and first.reason is TurnEndReason.COMPLETED
    r1 = _results(log, "r1")
    assert r1 and "alpha" in r1[0].message().text and "gamma" not in r1[0].message().text
    assert "offset" in r1[0].message().text  # 分页提示可见

    # 外部修改文件后再次显式 read_file：必须读到当前磁盘内容，不能用“已读过”代替。
    target.write_text("alpha\nBETA-CHANGED\ngamma\n", encoding="utf-8")
    agent.send("再读一次 ledger.py。")
    second = await agent.run_turn()
    assert second is not None and second.reason is TurnEndReason.COMPLETED
    r2 = _results(log, "r2")
    assert r2 and "BETA-CHANGED" in r2[0].message().text

    # 删除文件后读取：错误可见，不返回缓存旧内容。
    target.unlink()
    agent3, _fake3, log3 = await _build(
        tmp_path / "missing",
        [tool_stream([("r3", "read_file", {"path": "ledger.py"})]), text_stream("结束")],
        max_steps=4,
    )
    agent3.send("读取已删除的文件。")
    third = await agent3.run_turn()
    assert third is not None and third.reason is TurnEndReason.COMPLETED
    r3 = _results(log3, "r3")
    assert r3 and "file not found" in r3[0].message().text


async def test_context_sources_closed_replaced_and_failing_are_explicit(tmp_path: Path) -> None:
    # 关闭扩展来源：内置 Agent 独立工作。
    closed, fake_closed, _ = await _build(tmp_path / "closed", [text_stream("内置可用")])
    closed.send("你好")
    done = await closed.run_turn()
    assert done is not None and done.reason is TurnEndReason.COMPLETED
    assert (
        fake_closed.requests and "上下文来源不可用" not in fake_closed.requests[0].messages[0].text
    )

    # 替换来源：自定义 ContextSource 注入内容，observe 收到用户原话。
    custom = _CustomSource("custom", body="自定义来源：本任务使用实验配置。")
    replaced, fake_replaced, _ = await _build(
        tmp_path / "replaced", [text_stream("替换来源可用")], sources=(custom,)
    )
    replaced.send("请读取实验配置。")
    await replaced.run_turn()
    system = fake_replaced.requests[0].messages[0].text
    assert "自定义来源：本任务使用实验配置。" in system
    assert custom.seen == ["请读取实验配置。"]

    # 来源异常：明确报告不可用，内置仍完成，错误不拖垮 turn。
    broken = _CustomSource("broken_source", error=RuntimeError("boom"))
    failed, fake_failed, log_failed = await _build(
        tmp_path / "failed", [text_stream("内置兜底仍工作")], sources=(broken,)
    )
    failed.send("继续。")
    outcome = await failed.run_turn()
    assert outcome is not None and outcome.reason is TurnEndReason.COMPLETED
    system_failed = fake_failed.requests[0].messages[0].text
    assert "上下文来源不可用" in system_failed and "broken_source" in system_failed
    assert "不会用另一套数据静默替代" in system_failed
    assert "上下文来源不可用" in system_failed
    del log_failed

    # 权威记忆后端不可用：不得静默切到另一套数据或双写，明确报告 memory 不可用。
    memory_broken = MemorySource(_FailingMemoryStore())  # type: ignore[arg-type]
    memory_broken.observe("读取记忆")
    mem_agent, fake_mem, _log_mem = await _build(
        tmp_path / "memfail", [text_stream("内置仍工作")], sources=(memory_broken,)
    )
    mem_agent.send("读取长期偏好。")
    mem_outcome = await mem_agent.run_turn()
    assert mem_outcome is not None and mem_outcome.reason is TurnEndReason.COMPLETED
    mem_system = fake_mem.requests[0].messages[0].text
    assert "上下文来源不可用" in mem_system and "memory" in mem_system
    assert "用户偏好：" not in mem_system and "相关记忆：" not in mem_system
    assert "上下文来源不可用" in mem_system


async def test_task_end_releases_runtime_and_old_events_stay_auditable(tmp_path: Path) -> None:
    tools = [(f"synth_{i:02d}", "synthetic", f"合成工具 {i}") for i in range(30)]
    agent, fake, log = await _build(
        tmp_path,
        [
            tool_stream([("c1", "tool_load", {"names": ["synth_03"]})]),
            text_stream("旧任务结束"),
            text_stream("新任务完成"),
        ],
        tools=tools,
        max_steps=4,
    )
    agent.send("必须使用 SQLite 存储到 data/ledger.db。")
    first = await agent.run_turn()
    assert first is not None and first.reason is TurnEndReason.COMPLETED
    assert "synth_03" in agent._loaded_tools
    old_events = [e.seq for e in log.events]

    agent.send("新任务：总结今天的待办，不要使用旧任务要求。")
    second = await agent.run_turn()
    assert second is not None and second.reason is TurnEndReason.COMPLETED
    assert agent._loaded_tools == set()
    assert agent._task_state_cache is not None
    cached = agent._task_state_cache[1].core
    assert "新任务：总结今天的待办" in cached
    assert "SQLite" not in cached
    new_system = fake.requests[-1].messages[0].text
    # 临时要求不注入新任务；旧任务约束不再出现在核心块文本中。
    assert "必须使用 SQLite 存储到 data/ledger.db" not in new_system
    assert "synth_03" not in _tool_names(fake.requests[-1])
    # 历史事件仍完整保留在会话日志中，可供授权回查。
    assert all(e in [ev.seq for ev in log.events] for e in old_events)
    assert any("SQLite" in str(e.data) for e in log.events)
