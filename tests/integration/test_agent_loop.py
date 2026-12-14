"""Agent Loop 测试：断言**事件序列**，不断言文本。

为什么不断言文本：文本取决于模型，改一个字就红一片测试，于是没人敢改 prompt。
事件序列才是 Runtime 的契约——顺序错了就是 bug，说什么话不是。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.contracts.types import (
    FinishReason,
    ToolResultMessage,
    Usage,
)
from universal_agent.agent.intelligence.prompting.prompt import ContextSource
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.exceptions.errors import ErrorCode, LlmError
from universal_agent.agent.kernel.types.cancel import CancelCause
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentConfig
from universal_agent.agent.runtime.state.events import EVENT_TOOL_FINISH
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolImage,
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


async def test_plain_text_turn_event_sequence(tmp_path: Path) -> None:
    harness = Harness(
        tmp_path,
        [text_stream("你好", usage=Usage(input_tokens=10, output_tokens=2))],
        mode=PermissionMode.ALLOW,
    )
    agent, fake, log = await harness.build()

    agent.send("在吗")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.COMPLETED
    assert types_of(log) == [
        SessionEventType.USER_MESSAGE,
        SessionEventType.TURN_START,
        SessionEventType.STEP_START,
        SessionEventType.ASSISTANT_MESSAGE,
        SessionEventType.STEP_END,
        SessionEventType.TURN_END,
    ]
    assert result.usage.input_tokens == 10
    assert fake.calls == 1


async def test_system_prompt_is_admitted_once_per_session(tmp_path: Path) -> None:
    """system 文本不变时不许重复入院。

    每步都写一条一模一样的 `system/message`，日志会被同一个字符串塞满，
    而"规则什么时候改过"这个问题反而更难回答。
    """
    harness = Harness(
        tmp_path,
        [text_stream("一"), text_stream("二")],
        mode=PermissionMode.ALLOW,
    )
    agent, _fake, log = await harness.build()

    agent.send("第一句")
    await agent.run_turn()
    agent.send("第二句")
    await agent.run_turn()

    systems = [e for e in log.events if e.type is SessionEventType.SYSTEM_MESSAGE]
    assert len(systems) == 1, "两轮文本相同，只该入院一次"
    # 但两轮请求都必须看到它——入院一次不等于只用一次。
    assert log.surface()[0].role == "system"
    assert log.surface()[0].text == systems[0].data["message"]["content"][0]["text"]


async def test_request_and_log_agree_on_the_system_prompt(tmp_path: Path) -> None:
    """模型看到的 system 必须逐字等于日志里那条。

    这是"模型可见 ⟺ 已记录"对 system 的唯一检验方式：不比对就别声称做成了。
    """
    harness = Harness(tmp_path, [text_stream("ok")], mode=PermissionMode.ALLOW)
    agent, fake, log = await harness.build()
    agent.send("hi")
    await agent.run_turn()

    logged = [e.data["message"]["content"][0]["text"] for e in log.events
              if e.type is SessionEventType.SYSTEM_MESSAGE]
    assert logged == [fake.requests[0].messages[0].text]


async def test_request_contains_system_prompt_and_tools(tmp_path: Path) -> None:
    harness = Harness(tmp_path, [text_stream("ok")], mode=PermissionMode.ALLOW)
    agent, fake, log = await harness.build()
    agent.send("hi")
    await agent.run_turn()

    request = fake.requests[0]
    assert request.messages[0].role == "system"
    assert "Universal Agent" in request.messages[0].text
    assert str(tmp_path) in request.messages[0].text
    assert {schema.name for schema in request.tools} >= {"read_file", "shell", "echo"}
    assert request.session_id == str(log.session_id)


async def test_tool_call_round_trip(tmp_path: Path) -> None:
    script = [
        tool_stream([("c1", "echo", {"text": "hello"})]),
        text_stream("收到"),
    ]
    harness = Harness(tmp_path, script, mode=PermissionMode.ALLOW)
    agent, fake, log = await harness.build()
    agent.send("call the tool")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert harness.calls == ["hello"]
    assert types_of(log) == [
        SessionEventType.USER_MESSAGE,
        SessionEventType.TURN_START,
        SessionEventType.STEP_START,
        SessionEventType.ASSISTANT_MESSAGE,
        SessionEventType.TOOL_CALL,
        SessionEventType.TOOL_START,
        SessionEventType.TOOL_RESULT,
        SessionEventType.STEP_END,
        SessionEventType.STEP_START,
        SessionEventType.ASSISTANT_MESSAGE,
        SessionEventType.STEP_END,
        SessionEventType.TURN_END,
    ]
    # 第二个请求必须带上工具结果，否则模型会以为工具没跑过。
    second = fake.requests[1]
    tool_messages = [m for m in second.messages if m.role == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0].text == "hello"
    assert tool_messages[0].tool_call_id == "c1"


class _PictureHarness(Harness):
    """`echo` 之外再附一张图：`text` 当成图片的绝对路径。"""

    async def _echo(self, ctx: ToolContext, args: EchoArgs) -> ToolOutcome:
        self.calls.append(args.text)
        return ToolOutcome(
            content="已截图", images=[ToolImage(path=args.text, caption="当前屏幕")]
        )


async def test_tool_picture_reaches_the_next_request_as_a_path(tmp_path: Path) -> None:
    """工具交上来的附图要进到下一次请求里，而且只带**路径**（file://）：
    base64 进日志会让一行变成几 MB。编码发生在发请求那一刻（openai_compat）。"""
    picture = tmp_path / "view.jpg"
    picture.write_bytes(b"\xff\xd8\xff\xd9")
    script = [
        tool_stream([("c1", "echo", {"text": str(picture)})]),
        text_stream("看到了"),
    ]
    harness = _PictureHarness(tmp_path, script, mode=PermissionMode.ALLOW)
    agent, fake, log = await harness.build()
    agent.send("看一眼")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    results = [
        m for m in fake.requests[1].messages if isinstance(m, ToolResultMessage)
    ]
    assert len(results) == 1
    assert [type(block).__name__ for block in results[0].content] == ["TextBlock", "ImageBlock"]
    image = results[0].images[0]
    assert image.url is not None
    assert image.url.startswith("file://") and image.url.endswith("view.jpg")
    # 日志里存的同样是路径。
    stored = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
    assert len(stored) == 1
    dumped = json.dumps(stored[0].data, ensure_ascii=False)
    assert "view.jpg" in dumped and "base64" not in dumped


async def test_denied_tool_is_not_executed(tmp_path: Path) -> None:
    script = [
        tool_stream([("c2", "write_file", {"path": "x.txt", "content": "boom"})]),
        text_stream("failed"),
    ]
    harness = Harness(tmp_path, script, mode=PermissionMode.READONLY)
    agent, _, log = await harness.build()
    agent.send("write it")
    await agent.run_turn()

    results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
    assert results and results[0].tool_result_code() == ErrorCode.TOOL_DENIED
    assert not (tmp_path / "x.txt").exists()


async def test_ask_without_approver_denies(tmp_path: Path) -> None:
    script = [tool_stream([("c1", "write_file", {"path": "a.txt", "content": "x"})]), text_stream("ok")]
    harness = Harness(tmp_path, script, mode=PermissionMode.ASK)
    agent, _, log = await harness.build()
    agent.send("write")
    await agent.run_turn()

    results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
    assert results[0].tool_result_code() == ErrorCode.TOOL_DENIED
    assert not (tmp_path / "a.txt").exists()


async def test_cancel_mid_stream_persists_partial_message(tmp_path: Path) -> None:
    # 第 3 个 chunk 之后取消：fake 在每个 chunk 前检查 token。
    chunks = text_stream("这是一段会被打断的长回答" * 4, chunk_size=2)
    harness = Harness(tmp_path, [chunks], mode=PermissionMode.ALLOW)
    agent, _, log = await harness.build()

    bus = TypedEventBus()
    seen: list[int] = []

    async def cancel_after_three(payload: Any) -> None:
        seen.append(1)
        if len(seen) == 3:
            agent.cancel(CancelCause.USER)

    bus.on("agent/chunk", cancel_after_three)
    agent._bus = bus  # 测试注入：真实代码里 bus 由构造函数给出

    agent.send("讲个长故事")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.ABORTED
    assert result.cancel_cause == str(CancelCause.USER)
    assert result.interrupted is True

    assistant = [e for e in log.events if e.type is SessionEventType.ASSISTANT_MESSAGE]
    assert len(assistant) == 1
    message = assistant[0].message()
    assert message.interrupted is True
    assert message.finish is FinishReason.ABORTED
    assert message.text  # 半截内容必须留下

    turn_end = log.events[-1]
    assert turn_end.type is SessionEventType.TURN_END
    assert turn_end.data["reason"] == TurnEndReason.ABORTED


async def test_steering_is_visible_to_next_step(tmp_path: Path) -> None:
    script = [tool_stream([("c1", "echo", {"text": "one"})]), text_stream("done")]
    harness = Harness(tmp_path, script, mode=PermissionMode.ALLOW)
    agent, fake, _ = await harness.build()

    async def steer(payload: Any) -> None:
        if isinstance(payload, object) and type(payload).__name__ == "ToolFinished":
            agent.steer("顺便也检查一下测试")

    agent._bus.on(EVENT_TOOL_FINISH, steer)
    agent.send("开始")
    await agent.run_turn()

    second = fake.requests[1]
    assert any(m.role == "user" and "顺便" in m.text for m in second.messages)


async def test_llm_error_ends_turn_without_crashing(tmp_path: Path) -> None:
    harness = Harness(
        tmp_path,
        [LlmError("boom", code=ErrorCode.LLM_HTTP_ERROR, retryable=False)],
        mode=PermissionMode.ALLOW,
    )
    agent, _, log = await harness.build()
    agent.send("hi")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.ERROR
    assert result.error is not None and result.error["code"] == str(ErrorCode.LLM_HTTP_ERROR)
    assert log.events[-1].data["reason"] == TurnEndReason.ERROR


async def test_step_budget_blocks_turn(tmp_path: Path) -> None:
    script = [tool_stream([(f"c{i}", "echo", {"text": "loop"})]) for i in range(5)]
    harness = Harness(tmp_path, script, mode=PermissionMode.ALLOW)
    agent, _, log = await harness.build(max_steps=3)
    agent.send("loop forever")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.BLOCKED
    assert result.steps == 3
    assert log.events[-1].data["reason"] == TurnEndReason.BLOCKED


async def test_multi_turn_and_resume(tmp_path: Path) -> None:
    harness = Harness(tmp_path, [text_stream("第一轮"), text_stream("第二轮")], mode=PermissionMode.ALLOW)
    agent, _, log = await harness.build()
    agent.send("一")
    await agent.run_turn()
    agent.send("二")
    await agent.run_turn()

    session_id = log.session_id
    store = JsonlStore(tmp_path / "sessions")
    reloaded = await SessionLog.load(store, FrozenClock(start=START), session_id)
    surface = reloaded.surface()
    # 首条是 system：它现在是日志里的一条真实事件，所以重启之后仍然在。
    # 修之前这里第一条是 user——模型看到的规则在日志里根本没有出处。
    assert [m.role for m in surface] == ["system", "user", "assistant", "user", "assistant"]
    assert reloaded.last_turn() == 2
    assert reloaded.last_system_text() == surface[0].text


async def test_queued_inputs_collapse_into_one_turn(tmp_path: Path) -> None:
    """同一 turn 前连发的两句输入合并成一个 turn：拆成两轮会让模型分两次回答同一件事。"""
    harness = Harness(tmp_path, [text_stream("a")], mode=PermissionMode.ALLOW)
    agent, fake, log = await harness.build()
    agent.send("first")
    agent.send("second")
    results = await agent.run_until_idle()
    assert len(results) == 1
    assert fake.calls == 1
    user_messages = [e for e in log.events if e.type is SessionEventType.USER_MESSAGE]
    assert [e.message().text for e in user_messages] == ["first", "second"]


async def test_request_tools_are_sorted_and_stable(tmp_path: Path) -> None:
    harness = Harness(tmp_path, [text_stream("x")], mode=PermissionMode.ALLOW)
    agent, fake, _ = await harness.build()
    agent.send("hi")
    await agent.run_turn()
    names: list[str] = [schema.name for schema in fake.requests[0].tools]
    assert names == sorted(names)


async def test_sensitivity_of_event_ordering_after_tool(tmp_path: Path) -> None:
    """工具调用必须在执行前落盘：turn 中途崩溃时才能判断"跑没跑过"。"""
    script = [tool_stream([("c1", "echo", {"text": "x"})]), text_stream("ok")]
    harness = Harness(tmp_path, script, mode=PermissionMode.ALLOW)
    agent, _, log = await harness.build()
    agent.send("go")
    await agent.run_turn()

    seq = types_of(log)
    assert seq.index(SessionEventType.TOOL_START) < seq.index(SessionEventType.TOOL_RESULT)
    assert seq.count(SessionEventType.STEP_START) == 2
