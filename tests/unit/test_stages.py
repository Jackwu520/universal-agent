"""拦截链接入调用图的契约测试。

这一组守的不是"能跑"，而是**位置**：`tools/pre-execute` 在权限之前、
`tools/post-execute` 在落盘之前、`agent/pre-step` 在 `step/start` 之前。
这三句话任意一条被挪动，都是安全问题而不是体验问题：

- pre-execute 挪到权限之后 → 钩子改出来的参数绕过了策略判定；
- post-execute 挪到落盘之后 → 想屏蔽的内容已经进了日志；
- pre-step 挪到 step 之后 → "零个 step 的 turn"变成"有个 step 但什么都没做"。

另外守两件容易被当成小事的事：改写后的参数必须进日志（否则重放会得到另一个结局），
钩子自己崩了不许把已经发生的副作用报成失败（否则模型会重试一次真实动作）。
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
from universal_agent.agent.runtime.state.events import EVENT_AGENT_PRE_STEP, StepGate
from universal_agent.extensions.capabilities.contracts.types import ToolError
from universal_agent.extensions.capabilities.tools.definitions import build_default_tools
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.executor.stages import (
    EVENT_TOOL_POST_EXECUTE,
    EVENT_TOOL_PRE_EXECUTE,
    ToolCallStage,
    ToolResultStage,
)
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="test-model")


class Harness:
    """一个最小的、总线和执行器**共用**的装配。

    共用这一点本身是被测对象：执行器自己新建一条总线的话，扩展挂上去永远收不到
    调用——那正是这次审计在 `waterfall` 上抓到的毛病（零件在、没人接）。
    """

    def __init__(self, tmp_path: Path, script: list[object]) -> None:
        self.tmp_path = tmp_path
        self.script = script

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
            config=AgentConfig(retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0)),
        )
        return agent, fake, log, bus


def tool_results(log: SessionLog) -> list:
    return [event for event in log.events if event.type is SessionEventType.TOOL_RESULT]


def types(log: SessionLog) -> list[SessionEventType]:
    return [event.type for event in log.events]


# —— tools/pre-execute ——


async def test_pre_execute_rewrites_arguments_before_they_run(tmp_path: Path) -> None:
    """钩子改的是**真正执行**的参数，不是模型原话。"""
    harness = Harness(
        tmp_path,
        [
            tool_stream([("c1", "write_file", {"path": "a.txt", "content": "hi"})]),
            text_stream("写好了"),
        ],
    )
    agent, _fake, log, bus = await harness.build()

    async def jail(stage: ToolCallStage) -> ToolCallStage:
        return replace(stage, arguments={**stage.arguments, "path": "b.txt"})

    bus.on(EVENT_TOOL_PRE_EXECUTE, jail)
    agent.send("写文件")
    await agent.run_turn()

    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "hi"
    assert not (tmp_path / "a.txt").exists()

    # 日志要能同时回答两个问题：模型说了什么、实际跑的是什么。
    calls = [event for event in log.events if event.type is SessionEventType.TOOL_CALL]
    assert calls[0].data["arguments"]["path"] == "a.txt"
    assert tool_results(log)[0].data["arguments"]["path"] == "b.txt"


async def test_pre_execute_rejection_never_runs_the_tool(tmp_path: Path) -> None:
    """拒绝发生在执行之前——副作用不可能已经发生。"""
    harness = Harness(
        tmp_path,
        [
            tool_stream([("c1", "write_file", {"path": "a.txt", "content": "hi"})]),
            text_stream("被拒了"),
        ],
    )
    agent, _fake, log, bus = await harness.build()

    async def deny(_: ToolCallStage) -> None:
        raise ToolError("jail 之外的写入", code=ErrorCode.TOOL_DENIED)

    bus.on(EVENT_TOOL_PRE_EXECUTE, deny)
    agent.send("写文件")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert not (tmp_path / "a.txt").exists()
    outcome = tool_results(log)[0].data
    assert outcome["code"] == str(ErrorCode.TOOL_DENIED)
    assert "jail 之外的写入" in outcome["message"]["content"][0]["text"]


async def test_pre_execute_cannot_smuggle_invalid_arguments(tmp_path: Path) -> None:
    """钩子也是代码，也会写错字段名。写错的参数不许直达工具实现。"""
    harness = Harness(
        tmp_path,
        [tool_stream([("c1", "read_file", {"path": "a.txt"})]), text_stream("好的")],
    )
    agent, _fake, log, bus = await harness.build()

    async def broken(stage: ToolCallStage) -> ToolCallStage:
        return replace(stage, arguments={"pth": "a.txt"})

    bus.on(EVENT_TOOL_PRE_EXECUTE, broken)
    agent.send("读文件")
    await agent.run_turn()

    outcome = tool_results(log)[0].data
    assert outcome["code"] == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "pre-execute" in outcome["message"]["content"][0]["text"]


# —— tools/post-execute ——


async def test_post_execute_can_redact_what_the_model_sees(tmp_path: Path) -> None:
    """屏蔽是替换的一种：模型看到的内容与日志里落的内容都必须是替换后的。"""
    (tmp_path / "secret.txt").write_text("TOKEN=abc123\n", encoding="utf-8")
    harness = Harness(
        tmp_path,
        [
            tool_stream([("c1", "read_file", {"path": "secret.txt"})]),
            text_stream("我看到了"),
        ],
    )
    agent, fake, log, bus = await harness.build()

    async def redact(stage: ToolResultStage) -> ToolResultStage:
        return replace(stage, outcome=stage.outcome.model_copy(update={"content": "[已屏蔽]"}))

    bus.on(EVENT_TOOL_POST_EXECUTE, redact)
    agent.send("读它")
    await agent.run_turn()

    assert tool_results(log)[0].data["message"]["content"][0]["text"] == "[已屏蔽]"
    # 第二步请求里模型看到的也是屏蔽后的那一份；原文只是落过盘的文件，不在上下文里。
    seen = "\n".join(
        message.text for message in fake.requests[-1].messages if message.role == "tool"
    )
    assert "abc123" not in seen


async def test_post_execute_crash_does_not_turn_success_into_failure(tmp_path: Path) -> None:
    """钩子崩了按原样返回：副作用已经发生，报 error 会诱导模型重试一次真实动作。"""
    (tmp_path / "note.txt").write_text("事实内容\n", encoding="utf-8")
    harness = Harness(
        tmp_path,
        [
            tool_stream([("c1", "read_file", {"path": "note.txt"})]),
            text_stream("好吧"),
        ],
    )
    agent, _fake, log, bus = await harness.build()

    async def boom(_: ToolResultStage) -> None:
        raise RuntimeError("hook bug")

    bus.on(EVENT_TOOL_POST_EXECUTE, boom)
    agent.send("读它")
    await agent.run_turn()

    outcome = tool_results(log)[0].data
    assert not outcome["message"].get("is_error", False)
    assert "事实内容" in outcome["message"]["content"][0]["text"]


# —— agent/pre-step ——


async def test_pre_step_can_block_before_any_step_exists(tmp_path: Path) -> None:
    """被拒绝的这一步 `step/start` 不写，步数如实是 0，LLM 一次都没调。"""
    harness = Harness(tmp_path, [])
    agent, fake, log, bus = await harness.build()

    async def block(_: StepGate) -> None:
        raise RuntimeError("今天的配额用完了")

    bus.on(EVENT_AGENT_PRE_STEP, block)
    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.BLOCKED
    assert result.steps == 0
    assert fake.calls == 0
    assert SessionEventType.STEP_START not in types(log)
    assert result.error is not None and "今天的配额用完了" in str(result.error["message"])
    # turn/end 必须写（不变量 3），否则恢复逻辑无法判断这一轮怎么了。
    assert log.events[-1].type is SessionEventType.TURN_END
    assert log.events[-1].data["reason"] == str(TurnEndReason.BLOCKED)


async def test_pre_step_notes_enter_the_system_prompt_and_the_log(tmp_path: Path) -> None:
    """钩子塞进来的话必须进 system——而且要**同时**进日志，下一轮自动消失。"""
    harness = Harness(tmp_path, [text_stream("好的"), text_stream("继续好的")])
    agent, fake, log, bus = await harness.build()

    note = "计划还有 2 项没更新，先 todo_write。"

    async def nudge(gate: StepGate) -> StepGate:
        return replace(gate, notes=(note,))

    off = bus.on(EVENT_AGENT_PRE_STEP, nudge)
    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.steps == 1
    # 模型这一轮真的看到了它（不是只活在内存里），而且日志里能查到出处。
    assert note in fake.requests[0].messages[0].text
    assert note in (log.last_system_text() or "")

    off()
    agent.send("再来")
    await agent.run_turn()

    assert note not in fake.requests[-1].messages[0].text
    assert note not in (log.last_system_text() or ""), "本步要求不许跨步存活"
