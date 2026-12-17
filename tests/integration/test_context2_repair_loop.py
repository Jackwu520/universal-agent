"""UA-2 修复集 8..：运行时协同回归（工具按需发现 / 中断交接 / 摘要预算与统计）。

覆盖任务书：
- 05：大工具集按需发现：常驻工具 + 能力目录 + tool_search/tool_load 后提供完整定义；
  未加载的工具不出现在请求 tools 里；权限链不变；卸载后从已加载集合剔除；
- 04：步数耗尽等非正常结束后写入跨轮交接条目，下一次请求可见；任务结束清理运行时集合；
- 03：摘要请求按模型能力收紧推理/输出版本参数，并分别统计成功/降级/失败。
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.builder.compact import CompactionPlan, Compactor
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.repair import repair
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.contracts.types import (
    SystemMessage,
    TextBlock,
    UserMessage,
)
from universal_agent.agent.intelligence.routing.registry import (
    CallSpec,
    LlmRegistry,
    ModelCapability,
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
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import DangerLevel, PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="test-model")


class _EchoArgs(BaseModel):
    value: str = "x"


async def _build(
    tmp_path: Path,
    script: list[object],
    *,
    extra_tools: int = 0,
    danger: DangerLevel = DangerLevel.READ,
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
    for index in range(extra_tools):
        name = f"synth_{index:02d}"

        def make_handler(tool_name: str):
            async def handler(ctx: ToolContext, args: _EchoArgs) -> ToolOutcome:
                return ToolOutcome(content=f"ran {tool_name}:{args.value}", value={"ok": True})

            return handler

        registry.register(
            ToolDefinition(
                name=name,
                description=f"合成工具 {name}：用于按需发现与加载测试的示例能力。",
                args_model=_EchoArgs,
                handler=make_handler(name),
                danger=danger,
                category="synthetic",
                priority=80,
            )
        )
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=clock)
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
    )
    return agent, fake, log


def _tool_names(request: object) -> list[str]:
    tools = getattr(request, "tools", None) or []
    names: list[str] = []
    for item in tools:
        name = getattr(item, "name", None)
        if name is None and isinstance(item, dict):
            name = item.get("name")
        if name:
            names.append(str(name))
    return names


async def test_tool_discovery_large_catalog_load_invoke_and_unload(tmp_path: Path) -> None:
    agent, fake, log = await _build(
        tmp_path,
        [
            tool_stream([("c1", "tool_search", {"query": "synth_07", "limit": 3})]),
            tool_stream([("c2", "tool_load", {"names": ["synth_07"]})]),
            tool_stream([("c3", "synth_07", {"value": "ok"})]),
            text_stream("已完成"),
        ],
        extra_tools=40,
        max_steps=6,
    )
    agent.send("请使用合成能力 synth_07 完成任务。")
    result = await agent.run_turn()
    assert result is not None and result.reason is TurnEndReason.COMPLETED, result

    # 首个请求：大工具集下只声明常驻工具 + 发现入口，不包含未加载的 synth_07。
    first_names = _tool_names(fake.requests[0])
    assert "synth_07" not in first_names
    assert "tool_search" in first_names and "tool_load" in first_names
    assert "read_file" in first_names
    system = fake.requests[0].messages[0].text
    assert "可用工具能力目录" in system and "synth_07" in system
    assert "按需加载" in system

    # 检索结果来自注册元数据，能定位目标并提示用 tool_load 加载。
    results = [
        e
        for e in log.events
        if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "c1"
    ]
    assert (
        results
        and "synth_07" in results[0].message().text
        and "tool_load" in results[0].message().text
    )

    # tool_load 之后的下一次请求才提供完整参数定义；执行经统一权限/执行链成功。
    load_results = [
        e
        for e in log.events
        if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "c2"
    ]
    assert load_results and "已加载" in load_results[0].message().text
    invoked_request_names = _tool_names(fake.requests[2])
    assert "synth_07" in invoked_request_names
    tool_results = [
        e
        for e in log.events
        if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "c3"
    ]
    assert tool_results and "ran synth_07:ok" in tool_results[0].message().text

    # 卸载后：下一次请求不再声明该工具，已加载集合同步剔除，不保留失效定义。
    agent._executor.registry.unregister("synth_07")
    assert agent._tool_load(names=["synth_07"])["is_error"] is True
    assert "synth_07" not in agent._loaded_tools


async def test_tool_load_rejects_unknown_and_disabled_discovery(tmp_path: Path) -> None:
    agent, _fake, log = await _build(
        tmp_path,
        [
            tool_stream([("c1", "tool_load", {"names": ["no_such_tool"]})]),
            text_stream("找不到"),
        ],
        extra_tools=40,
    )
    agent.send("加载不存在的工具。")
    first = await agent.run_turn()
    assert first is not None and first.reason is TurnEndReason.COMPLETED
    results = [
        e
        for e in log.events
        if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "c1"
    ]
    assert results and "没有加载任何工具" in results[0].message().text

    # 关闭按需加载：旧路径（全部声明）回归，发现工具不再自动注册。
    agent2, fake2, _ = await _build(
        tmp_path / "off",
        [text_stream("旧路径")],
        extra_tools=40,
        tool_discovery=False,
    )
    agent2.send("你好")
    second = await agent2.run_turn()
    assert second is not None and second.reason is TurnEndReason.COMPLETED
    names = _tool_names(fake2.requests[0])
    assert "synth_00" in names and "tool_search" not in names


async def test_turn_outcome_handoff_after_step_budget_exhausted(tmp_path: Path) -> None:
    agent, fake, log = await _build(
        tmp_path,
        [
            tool_stream(
                [
                    (
                        "c1",
                        "todo_write",
                        {
                            "todos": [
                                {"content": "登记任务", "status": "completed"},
                                {"content": "重验受影响测试", "status": "pending"},
                            ]
                        },
                    )
                ]
            ),
            text_stream("已继续"),
        ],
        max_steps=1,
    )
    agent.send("重写存储并重验测试。")
    first = await agent.run_turn()
    assert first is not None and first.reason is TurnEndReason.BLOCKED, first

    outcomes = [
        e
        for e in log.events
        if e.type is SessionEventType.TASK_MEMORY
        and isinstance(e.data, dict)
        and (e.data.get("source") or {}).get("type") == "turn_outcome"
    ]
    assert len(outcomes) == 1

    agent.send("继续。")
    second = await agent.run_turn()
    assert second is not None and second.reason is TurnEndReason.COMPLETED
    system = fake.requests[1].messages[0].text
    assert "上次运行未正常结束" in system
    assert "重验受影响测试" in system
    assert "不会自动续跑" not in system
    assert agent.compaction_stats()["last_compaction_seq"] is None
    assert set(agent.compaction_stats()) >= {"success", "degraded", "failed"}


async def test_crashed_turn_outcome_backfilled_after_repair(tmp_path: Path) -> None:
    agent, fake, log = await _build(
        tmp_path,
        [
            text_stream("先完成一轮"),
            text_stream("已按上次状态继续"),
            text_stream("再继续"),
        ],
        max_steps=4,
    )
    agent.send("重写存储并重验测试。")
    first = await agent.run_turn()
    assert first is not None and first.reason is TurnEndReason.COMPLETED

    # 模拟强杀：turn 2 在工具执行中中断；修复只补写 tool/result(OUTCOME_UNKNOWN) 与
    # turn/end(interrupted)，进程内那条 turn_outcome 注册路径来不及运行。
    log.user_message("执行副作用写入 out.txt。")
    log.turn_start(2, permission="allow")
    log.step_start(2, 1)
    log.tool_call("c_kill", "write_file", {"path": "out.txt", "content": "x"}, turn=2, step=1)
    log.tool_start("c_kill", turn=2, step=1)
    await log.flush(durable=True)
    repaired = await repair(log)
    assert repaired and repaired[-1].type is SessionEventType.TURN_END
    assert not [
        e
        for e in log.events
        if e.type is SessionEventType.TASK_MEMORY
        and isinstance(e.data, dict)
        and (e.data.get("source") or {}).get("type") == "turn_outcome"
    ]

    agent.send("继续。")
    second = await agent.run_turn()
    assert second is not None and second.reason is TurnEndReason.COMPLETED
    system = fake.requests[1].messages[0].text
    assert "上次运行未正常结束（interrupted" in system
    assert "未决副作用" in system and "write_file[c_kill]" in system

    def _outcomes_of(turn: int) -> list[object]:
        return [
            e
            for e in log.events
            if e.type is SessionEventType.TASK_MEMORY
            and isinstance(e.data, dict)
            and (e.data.get("source") or {}).get("type") == "turn_outcome"
            and (e.data.get("source") or {}).get("turn") == turn
        ]

    assert len(_outcomes_of(2)) == 1
    # 幂等：下一轮不会为同一 turn 重复补登。
    agent.send("再继续。")
    third = await agent.run_turn()
    assert third is not None and third.reason is TurnEndReason.COMPLETED
    assert len(_outcomes_of(2)) == 1


async def test_discovery_entry_tools_kept_under_tight_tool_budget(tmp_path: Path) -> None:
    agent, _fake, _log = await _build(tmp_path, [], extra_tools=40)
    specs = agent._tool_specs()
    names = {spec.name: spec for spec in specs}
    messages = [
        SystemMessage(content=[TextBlock(text="x" * 800)]),
        UserMessage(content=[TextBlock(text="请核对任务状态")]),
    ]
    meter = agent._meter
    msg_tokens = sum(int(v) for v in meter.estimate_parts(messages, []).values())

    def _tool_cost(name: str) -> int:
        return int(meter.estimate_parts([], [names[name]]).get("tools", 0))

    # 让工具预算只够放"发现入口 + 已加载工具"，放不下再多一个普通常驻工具：
    # 旧排序下 read_file/write_file 会先占满预算，tool_search/tool_load 被裁掉。
    agent._loaded_tools.add("synth_07")
    must_cost = sum(_tool_cost(name) for name in ("tool_search", "tool_load", "synth_07"))
    chosen_spec: CallSpec | None = None
    for window in range(1200, 8000, 25):
        capability = ModelCapability(context_window=window, max_output_tokens=256)
        call_spec = CallSpec(provider="fake", model="test-model", capability=capability)
        decision = agent._input_budget_decision(call_spec)
        if not decision.enabled:
            continue
        reserve = max(64, min(256, decision.input_budget // 20))
        allowance = decision.input_budget - msg_tokens - reserve
        if must_cost <= allowance < must_cost + _tool_cost("read_file"):
            chosen_spec = call_spec
            break
    assert chosen_spec is not None

    fitted = agent._fit_tool_specs(specs, chosen_spec, messages)
    fitted_names = [spec.name for spec in fitted]
    assert {"tool_search", "tool_load", "synth_07"} <= set(fitted_names)
    assert "read_file" not in fitted_names
    assert len(fitted) < len(specs)


async def test_compaction_stats_and_reasoning_budget_by_capability(tmp_path: Path) -> None:
    clock = FrozenClock()
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))
    summary_text = (
        "【进展】\n- 已完成初步实现\n【未完成】\n- 重验测试\n【关键决定】\n- 存储使用 SQLite"
    )
    fake = FakeLlm([text_stream(summary_text)])
    llm = LlmRegistry()
    llm.register(fake, name="fake", make_default=SELECTION)
    compactor = Compactor(
        threshold_chars=10,
        keep_chars=5,
        summary_chars=1_800,
        summary_tokens=3_072,
        retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
    )
    plan = CompactionPlan(
        start_seq=1,
        end_seq=3,
        before_chars=12_000,
        units=3,
        transcript="user: 存储改用 SQLite，写到 data/ledger.db",
        carried="【进展】\n- 旧进展\n【未完成】\n- 迁移与重验\n【关键决定】\n- 旧存储 JSON Lines",
    )
    cap = ModelCapability(
        context_window=32_000,
        max_output_tokens=2_000,
        output_shares_window=False,
        reasoning_in_output=True,
        source="declared",
        note="reasoning occupies output budget",
    )
    spec = CallSpec(
        provider="fake",
        model="test-model",
        params={"max_tokens": 5_000, "reasoning_effort": "high"},
        capability=cap,
    )
    result = await compactor.summarize(
        plan,
        llm=llm,
        spec=spec,
        session_id=str(log.meta.session_id),
        task_state="任务：lt-1（轻量任务）\n- 关键约束：存储使用 SQLite",
    )
    assert result.degraded is False
    request = fake.requests[0]
    # 能力声明推理占输出配额：摘要正文上限收紧到 75%（2000*0.75=1500），不突破配置上限。
    assert request.max_tokens is not None and 0 < request.max_tokens <= int(2_000 * 0.75)
