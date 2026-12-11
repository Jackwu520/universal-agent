"""`agent/turn-stopping` 的契约测试。

这一组守的四件事，按重要性排序：

1. **零 handler 时行为不变。** 插口是决策链（`waterfall`），不是广播，所以它有
   能力改变主循环的结局——这正是"接线当天就要能证明没接线时逐字相同"的理由。
2. **NUDGE 真的能救回一次"提前收工"。** 提醒必须进下一步的 system（模型看得见）
   且同时进日志（回放得出来），而不是只在内存里喊了一句。
3. **NUDGE 不自造无界循环。** 每次都推回去的话，`max_steps` 仍是最后一道防线。
4. **策略崩溃不许把会话卡死。** handler 抛 `RuntimeError` 时退回旧行为（模型说完
   即结束），而不是"永不结束"——一个坏 handler 不该让所有会话一起挂住。
5. **归因不许丢。** 策略叫停是 `TURN_STOPPED`，预算用尽仍是 `UNKNOWN`：两者都收成
   `BLOCKED`，但下一步动作不同（改策略 / 加预算），码值必须能被程序区分。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentConfig
from universal_agent.agent.runtime.state.events import (
    EVENT_AGENT_TURN_STOPPING,
    TurnStopDecision,
    TurnStopGate,
)
from universal_agent.extensions.capabilities.tools.definitions import build_default_tools
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="test-model")


class Harness:
    def __init__(self, tmp_path: Path, script: list[object], *, max_steps: int = 8) -> None:
        self.tmp_path = tmp_path
        self.script = script
        self.max_steps = max_steps

    async def build(self) -> tuple[Agent, FakeLlm, SessionLog, TypedEventBus]:
        clock = FrozenClock()
        store = JsonlStore(self.tmp_path / "sessions")
        log = await SessionLog.create(
            store, clock, session_id=new_session_id(), cwd=str(self.tmp_path)
        )
        fake = FakeLlm(self.script)
        llm = LlmRegistry()
        llm.register(fake, name="fake", make_default=SELECTION)

        bus = TypedEventBus()
        execution = LocalExecution(Workspace(self.tmp_path))
        registry = ToolRegistry()
        registry.extend(build_default_tools(execution))
        executor = ToolExecutor(
            registry, Policy(mode=PermissionMode.ALLOW), clock=clock, bus=bus
        )
        agent = Agent(
            log=log,
            llm=llm,
            executor=executor,
            bus=bus,
            selection=SELECTION,
            clock=clock,
            config=AgentConfig(
                max_steps=self.max_steps,
                retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
            ),
        )
        return agent, fake, log, bus


def types_of(log: SessionLog) -> list[SessionEventType]:
    return [
        event.type
        for event in log.events
        if event.type
        not in (SessionEventType.SESSION_CREATED, SessionEventType.SYSTEM_MESSAGE)
    ]


async def test_no_handler_keeps_the_old_completion_path(tmp_path: Path) -> None:
    """零 handler：无工具调用的一轮照旧 `COMPLETED`，事件序列与旧路径逐字相同。"""
    harness = Harness(tmp_path, [text_stream("你好")])
    agent, fake, log, bus = await harness.build()
    assert bus.listener_count(EVENT_AGENT_TURN_STOPPING) == 0

    agent.send("在吗")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.COMPLETED
    assert result.steps == 1
    assert fake.calls == 1
    assert types_of(log) == [
        SessionEventType.USER_MESSAGE,
        SessionEventType.TURN_START,
        SessionEventType.STEP_START,
        SessionEventType.ASSISTANT_MESSAGE,
        SessionEventType.STEP_END,
        SessionEventType.TURN_END,
    ]
    assert log.events[-1].data["reason"] == str(TurnEndReason.COMPLETED)


async def test_nudge_keeps_the_turn_alive_and_puts_the_note_in_the_next_system(
    tmp_path: Path,
) -> None:
    """goal 没完成时策略要求 NUDGE → 不结束，下一步的 system 里看得到那句提醒。

    同时守"不自造无界循环"：策略一直推回去时，最终仍由 `max_steps` 收成 `BLOCKED`。
    """
    note = "目标还没完成：先 update_goal，再收工。"
    # 3 次模型输出都被推回去 → 撞 max_steps=3 收 BLOCKED。第 4 条不该被调用。
    harness = Harness(
        tmp_path,
        [text_stream("做完了"), text_stream("真的做完了"), text_stream("我保证做完了")],
        max_steps=3,
    )
    agent, fake, log, bus = await harness.build()

    async def nudge(gate: TurnStopGate) -> TurnStopGate:
        # 只推"想收工"的那一步：这就是"模型自报完成、但策略不同意"的形状。
        if gate.tool_calls == 0:
            return replace(gate, decision=TurnStopDecision.NUDGE, notes=(note,))
        return gate

    bus.on(EVENT_AGENT_TURN_STOPPING, nudge)
    agent.send("做掉它")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.BLOCKED
    # 被推回去的每一步都真跑了一次模型（3 步 = 3 次调用），没有多余的那第 4 次。
    assert fake.calls == 3
    assert result.steps == 3
    # 模型在**被推回来的那一步**真的看到了提醒：第 1 步不该有，第 2 步必须有。
    assert note not in fake.requests[0].messages[0].text
    assert note in fake.requests[1].messages[0].text
    assert note in fake.requests[2].messages[0].text
    # 日志里也有出处（模型可见 ⟺ 已记录），否则"它当时被告知了什么"无从回放。
    assert note in (log.last_system_text() or "")
    # 每个 step/start 都必须配对 step/end：提醒不能靠偷步数来实现。
    seq = types_of(log)
    assert seq.count(SessionEventType.STEP_START) == 3
    assert seq.count(SessionEventType.STEP_END) == 3
    assert log.events[-1].data["reason"] == str(TurnEndReason.BLOCKED)


async def test_stop_ends_the_turn_as_blocked_with_the_gate_reason(tmp_path: Path) -> None:
    """策略返回 STOP → `BLOCKED`，且 error.message 就是 gate.reason（原因不许被改写）。"""
    reason = "目标已完成，但模型在无进展地打磨"
    harness = Harness(tmp_path, [text_stream("再来一版")])
    agent, fake, _log, bus = await harness.build()

    async def stop(gate: TurnStopGate) -> TurnStopGate:
        return replace(gate, decision=TurnStopDecision.STOP, reason=reason)

    bus.on(EVENT_AGENT_TURN_STOPPING, stop)
    agent.send("继续磨")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.BLOCKED
    assert result.error is not None
    assert result.error["message"] == reason
    # 归因必须可被程序判定：STOP 是"有人按规则叫停"，不是 `UNKNOWN`（那是兜底/写崩了）。
    assert result.error["code"] == str(ErrorCode.TURN_STOPPED)
    # STOP 发生在模型已经产出之后，不是"这一步没跑"。
    assert fake.calls == 1
    assert result.steps == 1
    assert result.text == "再来一版"


async def test_stop_with_tool_calls_runs_the_tools_before_stopping(tmp_path: Path) -> None:
    """本步**有工具调用**时策略返回 STOP → 先把工具跑完，再以 `BLOCKED` 收工。

    这是原任务书没写、实现时补出来的一条语义：STOP 的意思是"跑完这一批就收工"，
    而不是"把这一批丢掉"。理由不是礼貌，是协议——跳过会在日志里留下一条没有结果的
    `assistant.tool_calls`，下一次请求网关会判成协议错误，整个会话从此发不出去。

    所以这里守四件事，任一条红了都说明"收工"压过了"工具必须先有结果"：

    1. `tool/result` 真的存在且认的是同一个 `tool_call_id`（不是只有 `tool/call`）；
    2. 收工方式仍是 `BLOCKED`，`error.message` 就是策略给的 `reason`（原因不被改写）；
    3. `step/start` 与 `step/end` 数量相等（不许为了收工留下半个 step）；
    4. 模型只被调用 1 次、`steps == 1`（工具执行不额外拉一次模型）。
    """
    reason = "目标已完成，别再折腾了"
    # 只给一条脚本：第 2 次调用模型会直接炸（script exhausted），第 4 条断言因此不是纸面的。
    # `list_dir` 是只读工具，工作区是 tmp_path，不写盘、不联网。
    harness = Harness(tmp_path, [tool_stream([("c1", "list_dir", {"path": "."})])])
    agent, fake, log, bus = await harness.build()

    async def stop(gate: TurnStopGate) -> TurnStopGate:
        return replace(gate, decision=TurnStopDecision.STOP, reason=reason)

    bus.on(EVENT_AGENT_TURN_STOPPING, stop)
    agent.send("看一眼目录就收工")
    result = await agent.run_turn()

    assert result is not None
    # (1) 工具确实执行了：日志里有 tool/result，且配得上那条 tool/call。
    calls = [e for e in log.events if e.type is SessionEventType.TOOL_CALL]
    results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
    assert [e.data["tool_call_id"] for e in calls] == ["c1"]
    assert len(results) == 1
    payload = results[0].data["message"]
    assert isinstance(payload, dict)
    assert payload["tool_call_id"] == "c1"
    # 跑成功了，不是"用一条报错结果顶替执行"，而且确实返回了目录内容。
    assert results[0].tool_result_code() is None
    assert payload["is_error"] is False
    content = payload["content"]
    assert isinstance(content, list) and content
    first = content[0]
    assert isinstance(first, dict)
    assert isinstance(first["text"], str) and first["text"].strip()
    # (2) 结局是策略要求的 BLOCKED，原因逐字保留。
    assert result.reason is TurnEndReason.BLOCKED
    assert result.error is not None
    assert result.error["message"] == reason
    assert result.error["code"] == str(ErrorCode.TURN_STOPPED)
    # (3) 事件不许失衡：一个 step 开一次、关一次。
    seq = types_of(log)
    assert seq.count(SessionEventType.STEP_START) == seq.count(SessionEventType.STEP_END) == 1
    # 顺序也是契约：工具结果先落地，turn 才收尾。
    assert seq.index(SessionEventType.TOOL_RESULT) < seq.index(SessionEventType.TURN_END)
    # (4) 工具执行没有换来第二次模型调用。
    assert fake.calls == 1
    assert result.steps == 1


async def test_step_budget_exhaustion_stays_unknown(tmp_path: Path) -> None:
    """守护：`max_steps` 耗尽的错误码仍是 `UNKNOWN`，不许被顺手并入 `TURN_STOPPED`。

    两条路的收尾都是 `BLOCKED`，但归因不同：一个是"策略叫停"（下一步改策略），
    一个是"预算用尽"（下一步加预算）。合并会让人只能看 message 猜。
    """
    harness = Harness(
        tmp_path,
        [
            tool_stream([("c1", "echo", {"text": "loop"})]),
            tool_stream([("c2", "echo", {"text": "loop"})]),
        ],
        max_steps=2,
    )
    agent, _fake, log, _bus = await harness.build()

    agent.send("一直跑")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.BLOCKED
    assert result.steps == 2
    assert result.error is not None
    assert result.error["code"] == str(ErrorCode.UNKNOWN)
    assert "step budget exhausted (2)" in result.error["message"]
    assert log.events[-1].data["reason"] == str(TurnEndReason.BLOCKED)


async def test_handler_crash_fails_open_to_the_old_behavior(tmp_path: Path) -> None:
    """handler 抛 `RuntimeError` → 退回旧行为（`COMPLETED`），异常不外泄、不卡死。"""
    harness = Harness(tmp_path, [text_stream("好的")])
    agent, fake, log, bus = await harness.build()

    async def boom(_: TurnStopGate) -> None:
        raise RuntimeError("策略写错了")

    bus.on(EVENT_AGENT_TURN_STOPPING, boom)
    agent.send("hi")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.COMPLETED
    assert result.error is None
    assert fake.calls == 1
    assert len(log.events) >= 1 and log.events[-1].data["reason"] == str(TurnEndReason.COMPLETED)
