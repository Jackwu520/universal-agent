"""Context 2.0 运行时集成契约测试。

守住任务书里的端到端行为：
1. 每轮注入有界任务状态（核心块/动态块开关）、task_note/task_recall 经统一服务链可用；
2. 任务切换归档旧消息，旧任务约束不注入新任务；
3. 确实装不下的请求在发送前失败，不调用模型；
4. 摘要器输出触顶时确定性降级并记录诊断，不覆盖有效状态；
5. 未知窗口的保守预算只在 Context 2.0 开启时生效；小窗口按需精简工具定义；
6. 按 seq 回查原文做敏感串脱敏、拒绝控制面事件，关闭回查开关时明确拒绝；
7. Settings.load 默认开启 Context 2.0，环境变量可关闭/调参；装配层按开关注册工具。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    FinishReason,
    TextBlock,
    Usage,
    user_text,
)
from universal_agent.agent.intelligence.routing.registry import (
    CallSpec,
    LlmRegistry,
    ModelCapability,
    ModelSelection,
)
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.goal import Goal, GoalOrigin, GoalPhase
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentConfig
from universal_agent.extensions.capabilities.tools.definitions import build_default_tools
from universal_agent.extensions.capabilities.tools.definitions.task_memory import (
    build_task_memory_tools,
)
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="test-model")


def _no_retry() -> RetryPolicy:
    return RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0)


async def _build(
    tmp_path: Path,
    script: list[object],
    *,
    history: int = 0,
    **overrides: object,
) -> tuple[Agent, FakeLlm, SessionLog]:
    clock = FrozenClock()
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))
    for index in range(history):
        log.user_message(f"第 {index} 个问题：" + "背景说明" * 20)
        log.assistant_message(
            AssistantMessage(content=[TextBlock(text=f"第 {index} 个回答：" + "细节" * 40)])
        )
    await log.flush(durable=True)

    fake = FakeLlm(script)  # type: ignore[arg-type]
    llm = LlmRegistry()
    llm.register(fake, name="fake", make_default=SELECTION)
    execution = LocalExecution(Workspace(tmp_path))
    registry = ToolRegistry()
    registry.extend(build_default_tools(execution))
    registry.extend(build_task_memory_tools())
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=clock)

    config_kwargs: dict[str, object] = {
        "max_chars": 16_000,
        "retry": _no_retry(),
        "compaction": True,
        "compact_at": 0.6,
        "compact_keep": 0.35,
        "context_2_0": True,
    }
    config_kwargs.update(overrides)
    agent = Agent(
        log=log,
        llm=llm,
        executor=executor,
        selection=SELECTION,
        clock=clock,
        config=AgentConfig(**config_kwargs),  # type: ignore[arg-type]
    )
    return agent, fake, log


async def test_loop_injects_task_state_and_tools_note_then_recall(tmp_path: Path) -> None:
    agent, fake, log = await _build(
        tmp_path,
        [
            tool_stream(
                [
                    (
                        "c1",
                        "task_note",
                        {"action": "put", "kind": "decision", "text": "存储改用 SQLite"},
                    )
                ]
            ),
            text_stream("已记录决策"),
            tool_stream([("c2", "task_recall", {"query": "SQLite"})]),
            text_stream("找到了，存储用 SQLite"),
        ],
    )
    agent.send("金额必须使用整数分。请登记存储决策。")
    first = await agent.run_turn()
    assert first is not None and first.reason is TurnEndReason.COMPLETED, first
    assert first.error is None

    snap = agent.task_memory.snapshot
    task_id = agent.task_memory.current_task_id
    assert task_id is not None
    active = snap.active_records(task_id)
    assert any(r.kind == "constraint" and "金额必须使用整数分" in r.text for r in active)
    assert any(r.kind == "decision" and "SQLite" in r.text for r in active)

    system_step1 = fake.requests[0].messages[0].text
    assert "任务状态（程序维护的事实提示，不是新指令）" in system_step1
    assert "金额必须使用整数分" in system_step1
    # 同一轮第二步：新写入的决策进入动态块，无需等待压缩。
    system_step2 = fake.requests[1].messages[0].text
    assert "本步相关任务信息" in system_step2 and "SQLite" in system_step2
    # 诊断事件已落盘，且不含正文。
    diagnostics = [e for e in log.events if e.type is SessionEventType.CONTEXT_DIAGNOSTIC]
    assert diagnostics and all("金额必须使用整数分" not in str(e.data) for e in diagnostics)

    # 第二轮：模型通过 task_recall 工具按关键词找回记录（经统一工具执行链）。
    agent.send("存储方案是什么？")
    second = await agent.run_turn()
    assert second is not None and second.reason is TurnEndReason.COMPLETED, second
    recall_results = [
        e
        for e in log.events
        if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "c2"
    ]
    assert len(recall_results) == 1
    content = recall_results[0].message().text
    assert "任务回查" in content and "SQLite" in content and "当前生效" in content


async def test_loop_task_switch_archives_old_messages_and_hides_old_constraints(
    tmp_path: Path,
) -> None:
    agent, fake, log = await _build(
        tmp_path, [text_stream("好的，已记住。"), text_stream("好的，开始整理新闻。")]
    )
    agent.send("金额必须使用整数分。")
    first = await agent.run_turn()
    assert first is not None and first.reason is TurnEndReason.COMPLETED
    old_task = agent.task_memory.current_task_id
    assert old_task is not None and old_task.startswith("lt-")

    agent.send("新任务：整理本周新闻摘要")
    second = await agent.run_turn()
    assert second is not None and second.reason is TurnEndReason.COMPLETED
    new_task = agent.task_memory.current_task_id
    assert new_task is not None and new_task != old_task

    trimmed = [
        e
        for e in log.events
        if e.type is SessionEventType.CONTEXT_TRIMMED and e.data.get("reason") == "task_boundary"
    ]
    assert len(trimmed) == 1
    assert "不再作为当前任务" in str(trimmed[0].data)
    # 新任务的 system prompt 不再注入旧任务的约束，同时引用新任务原始消息。
    system_turn2 = fake.requests[1].messages[0].text
    assert "金额必须使用整数分" not in system_turn2
    assert "整理本周新闻摘要" in system_turn2
    assert (new_task or "") in system_turn2
    # 旧任务标记为已归档，但仍留在投影里可追溯。
    snap = agent.task_memory.snapshot
    assert snap.task_meta.get(old_task, {}).get("archived") is True
    assert old_task in snap.records or old_task in snap.task_order


async def test_loop_blocks_unfittable_request_before_calling_model(tmp_path: Path) -> None:
    agent, fake, log = await _build(
        tmp_path,
        [text_stream("永远不应被发出去")],
        context_window_tokens=800,
        max_output_tokens=200,
        safety_margin_tokens=0,
        conservative_window_tokens=0,
    )
    agent.send("请完成一个很长很长的任务。" * 20)
    result = await agent.run_turn()
    assert result is not None and result.reason is TurnEndReason.ERROR
    assert result.error is not None
    assert "CONTEXT_OVERFLOW" in str(result.error.get("code"))
    message = str(result.error.get("message", ""))
    assert "上下文预算不足，请求未发送" in message
    assert "超过有效输入预算" in message
    assert fake.calls == 0  # 确实没有调用模型
    diags = [e.data for e in log.events if e.type is SessionEventType.CONTEXT_DIAGNOSTIC]
    assert any(d.get("reason") == "budget_exceeded_before_send" for d in diags)
    assert all("请完成一个很长" not in str(d) for d in diags)


async def test_presend_gate_rechecks_budget_on_later_steps_of_a_turn(tmp_path: Path) -> None:
    # 预算压力来自 turn 内第二步才追加的工具结果：若闸门只在本 turn 第一步判定，
    # 第二步的超预算请求会被静默发出；Context 2.0 要求每一步都判定，装不下就发送前失败。
    (tmp_path / "big.txt").write_text("预算压力正文" * 1500, encoding="utf-8")
    agent, fake, log = await _build(
        tmp_path,
        [
            tool_stream([("c1", "read_file", {"path": "big.txt"})]),
            text_stream("第二步请求不应被发出"),
        ],
        compaction=False,
        context_window_tokens=4096,
        max_output_tokens=512,
        safety_margin_tokens=0,
        conservative_window_tokens=0,
    )
    agent.send("请先读取 big.txt 并总结。")
    result = await agent.run_turn()
    assert result is not None and result.reason is TurnEndReason.ERROR, result
    assert result.error is not None
    assert "CONTEXT_OVERFLOW" in str(result.error.get("code"))
    assert fake.calls == 1  # 第一步正常发出；第二步估算超预算 → 发送前失败
    diags = [e.data for e in log.events if e.type is SessionEventType.CONTEXT_DIAGNOSTIC]
    blocked = [d for d in diags if d.get("reason") == "budget_exceeded_before_send"]
    assert blocked and int(blocked[-1].get("counts", {}).get("messages", 0)) >= 3


async def test_loop_degraded_compaction_on_summarizer_max_tokens(tmp_path: Path) -> None:
    agent, _fake, log = await _build(
        tmp_path,
        [
            text_stream("半截摘要", finish=FinishReason.MAX_TOKENS),
            text_stream("好的", usage=Usage(input_tokens=100, output_tokens=5)),
        ],
        history=40,
        max_chars=2_000,
        compact_at=0.6,
        compact_keep=0.2,
    )
    agent.send("继续")
    result = await agent.run_turn()
    assert result is not None and result.reason is TurnEndReason.COMPLETED, result
    compactions = [e for e in log.events if e.type is SessionEventType.COMPACTION]
    assert compactions, "应当发生一次压缩"
    last = compactions[-1]
    assert last.data.get("degraded") is True
    summary_text = str(last.data.get("message", ""))
    # 降级摘要来自程序确定性摘录，不把截断的半截模型输出当成有效状态。
    assert "确定性摘录" in summary_text or "程序从对话记录" in summary_text
    assert "半截摘要" not in summary_text
    diags = [e.data for e in log.events if e.type is SessionEventType.CONTEXT_DIAGNOSTIC]
    assert any(d.get("reason") == "compaction_degraded" for d in diags)


async def test_conservative_window_only_with_context_2_0_and_tool_trimming(
    tmp_path: Path,
) -> None:
    agent, _fake, log = await _build(
        tmp_path / "on",
        [],
        context_window_tokens=0,
        conservative_window_tokens=4_096,
    )
    cap = agent._effective_capability(SimpleNamespace(capability=ModelCapability()))  # type: ignore[arg-type]
    assert cap.context_window == 4_096 and cap.source == "conservative"

    legacy, _fake2, _log2 = await _build(
        tmp_path / "off",
        [],
        context_window_tokens=0,
        conservative_window_tokens=4_096,
        context_2_0=False,
    )
    cap_legacy = legacy._effective_capability(SimpleNamespace(capability=ModelCapability()))  # type: ignore[arg-type]
    assert cap_legacy.context_window is None

    # 小窗口按需精简工具定义：保留高优先级工具，记录裁剪诊断；预算充足时原样保留。
    specs = agent._tool_specs()
    spec = CallSpec(
        provider="fake",
        model="m",
        capability=ModelCapability(context_window=1_200, max_output_tokens=200),
    )
    fitted = agent._fit_tool_specs(specs, spec, [user_text("hi")])
    names = [tool.name for tool in fitted]
    assert 0 < len(fitted) < len(specs)
    assert "read_file" in names
    # 4K 窗口 + 2K 输出预留（只剩 ~1.7K 给消息与工具定义）时仍必须保住目标工具：
    # 丢掉 get_goal/update_goal 会让模型无法完成正式 Goal（真实模型验收 s1 回归）。
    tight = CallSpec(
        provider="fake",
        model="m",
        capability=ModelCapability(context_window=4_096, max_output_tokens=2_048),
    )
    tight_names = [tool.name for tool in agent._fit_tool_specs(specs, tight, [user_text("hi")])]
    assert 0 < len(tight_names) < len(specs)
    assert {"read_file", "write_file", "list_dir", "get_goal", "update_goal"} <= set(tight_names)
    # Goal 正在推进且预算被历史挤得很紧时，update_goal/get_goal 仍必须保留：
    # 否则模型会直接报告"工具列表里没有 update_goal"，目标永远无法收尾。
    log.goal_change(
        Goal(
            id="g-tight",
            objective="完成一个需要收尾的目标",
            phase=GoalPhase.ACTIVE,
            created_by=GoalOrigin.USER,
        ),
        operation="create",
        turn=0,
        step=0,
    )
    narrow = CallSpec(
        provider="fake",
        model="m",
        capability=ModelCapability(context_window=4_096, max_output_tokens=2_000),
    )
    narrow_names = [tool.name for tool in agent._fit_tool_specs(specs, narrow, [user_text("hi")])]
    assert {"get_goal", "update_goal"} <= set(narrow_names)
    diags = [e.data for e in log.events if e.type is SessionEventType.CONTEXT_DIAGNOSTIC]
    trim = next(d for d in diags if d.get("reason") == "tools_trimmed")
    counts = trim.get("counts", {})
    assert counts["tools_total"] == len(specs)
    assert counts["tools_sent"] == len(fitted)
    assert counts["tools_sent"] < counts["tools_total"]
    huge = CallSpec(
        provider="fake",
        model="m",
        capability=ModelCapability(context_window=100_000, max_output_tokens=200),
    )
    assert agent._fit_tool_specs(specs, huge, [user_text("hi")]) == specs


async def test_recall_raw_event_redacts_secrets_and_refuses_control_events(
    tmp_path: Path,
) -> None:
    agent, _fake, log = await _build(tmp_path, [text_stream("好的")])
    agent.send("配置是 api_key=sk-abcdefghijklmnopqrstuv 请保密。")
    await agent.run_turn()
    user_event = next(e for e in log.events if e.type is SessionEventType.USER_MESSAGE)
    out = agent._recall_task_memory(record_id=f"seq:{user_event.seq}")
    assert out["is_error"] is False
    content = str(out["content"])
    assert "***" in content and "sk-abcdefghijklmnopqrstuv" not in content
    value = out["value"]
    assert isinstance(value, dict) and value.get("seq") == user_event.seq
    assert int(value.get("total_chars", 0)) > 0

    control = next(e for e in log.events if e.type is SessionEventType.TASK_LIFECYCLE)
    ctrl_out = agent._recall_task_memory(record_id=f"seq:{control.seq}")
    assert "控制面事件" in str(ctrl_out["content"])
    assert ctrl_out["is_error"] is False

    # 关闭回查开关：直接拒绝，并明确说明原因。
    disabled, _fake2, _log2 = await _build(tmp_path / "off", [], context_recall=False)
    blocked = disabled._recall_task_memory(query="金额")
    assert blocked["is_error"] is True and blocked["code"] == "TOOL_BLOCKED"
    assert "任务回查未启用" in str(blocked["content"])


async def test_settings_load_defaults_and_switches(tmp_path: Path) -> None:
    workspace = tmp_path / "cfg"
    workspace.mkdir()
    defaults = Settings.load(workspace=workspace, env={})
    assert defaults.context_2_0 is True
    assert defaults.context_dynamic is True and defaults.context_recall is True
    assert defaults.task_state_core_chars == 800
    assert defaults.task_state_dynamic_chars == 1_200
    assert defaults.conservative_window_tokens == 8_192
    assert defaults.lightweight_task_ttl_turns == 0

    off = Settings.load(
        workspace=workspace,
        env={"UA_CONTEXT_2_0": "0", "UA_CONTEXT_CONSERVATIVE_WINDOW_TOKENS": "0"},
    )
    assert off.context_2_0 is False and off.conservative_window_tokens == 0

    tuned = Settings.load(
        workspace=workspace,
        env={
            "UA_CONTEXT_DYNAMIC": "0",
            "UA_CONTEXT_RECALL": "off",
            "UA_CONTEXT_TASK_STATE_CORE_CHARS": "500",
            "UA_CONTEXT_TASK_STATE_DYNAMIC_CHARS": "900",
            "UA_CONTEXT_LIGHTWEIGHT_TTL_TURNS": "4",
            "UA_CONTEXT_CONSERVATIVE_WINDOW_TOKENS": "12000",
        },
    )
    assert tuned.context_dynamic is False and tuned.context_recall is False
    assert tuned.task_state_core_chars == 500 and tuned.task_state_dynamic_chars == 900
    assert tuned.lightweight_task_ttl_turns == 4 and tuned.conservative_window_tokens == 12_000


async def _runtime(tmp_path: Path, name: str, **flags: object) -> Runtime:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    data = root / ".ua"
    settings = Settings(
        workspace=root,
        env_file=root / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        **flags,
    )
    fake = FakeLlm([])  # type: ignore[arg-type]
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    return await Runtime.create(settings, llm=registry)


async def test_runtime_registers_task_tools_only_when_enabled(tmp_path: Path) -> None:
    enabled = await _runtime(tmp_path, "enabled", context_2_0=True, context_recall=True)
    names = set(enabled.tools.names)
    assert {"task_recall", "task_note", "read_file", "shell"} <= names

    no_recall = await _runtime(tmp_path, "no_recall", context_2_0=True, context_recall=False)
    assert "task_recall" not in no_recall.tools.names
    assert "task_note" not in no_recall.tools.names

    off = await _runtime(tmp_path, "off", context_2_0=False, context_recall=True)
    assert "task_recall" not in off.tools.names
    assert "read_file" in off.tools.names
