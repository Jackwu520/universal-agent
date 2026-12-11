"""漂移检测：什么时候该提醒，什么时候闭嘴。

这份测试的重点是**不该报的时候不报**。一个总在报警的检测器，用户学会的第一件事
就是无视它——那时它再准也没用了。所以一半用例在断言 `None`。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.agent_loop.drift import DriftDetector
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentConfig
from universal_agent.agent.runtime.state.events import EVENT_DRIFT
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import DangerLevel, PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="test-model")
START = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
BOOM = "command failed: cannot find module"


def fail(detector: DriftDetector, *, step: int, args: dict[str, Any] | None = None) -> None:
    detector.record_call(
        "shell", args or {"cmd": "npm test"}, is_error=True, code="TOOL_FAILED", content=BOOM
    )


# —— 信号一：重复失败 ——


def test_third_identical_failure_fires_then_again_at_sixth() -> None:
    detector = DriftDetector()

    fired: list[int] = []
    for step in range(1, 7):
        fail(detector, step=step)
        if detector.after_step(step):
            fired.append(step)

    # 1、2 次还能解释成"试一下别的写法"，第 3 次已经完全一样了。
    # 之后每 3 次再提一次：模型忽略第一次提醒时还有第二次机会。
    assert fired == [3, 6]


def test_different_arguments_are_not_the_same_failure() -> None:
    detector = DriftDetector()

    fail(detector, step=1, args={"cmd": "npm test"})
    fail(detector, step=2, args={"cmd": "npm run lint"})
    fail(detector, step=3, args={"cmd": "npm run build"})

    assert detector.after_step(3) is None


def test_success_resets_the_counter() -> None:
    """修好了就不该再被提醒——计数不清零的话，一次修好之后永远欠着一笔账。"""
    detector = DriftDetector()

    fail(detector, step=1)
    fail(detector, step=2)
    detector.record_call(
        "shell", {"cmd": "npm test"}, is_error=False, code=None, content="ok"
    )
    fail(detector, step=4)
    fail(detector, step=5)

    assert detector.after_step(5) is None


def test_noise_in_error_text_does_not_split_the_signature() -> None:
    """`line 42` 与 `line 43` 是同一类错。不抹数字就永远凑不满阈值。"""
    detector = DriftDetector()

    for step, line in enumerate([42, 43, 99], start=1):
        detector.record_call(
            "shell",
            {"cmd": "python x.py"},
            is_error=True,
            code="TOOL_FAILED",
            content=f"Traceback ...\n  File \"x.py\", line {line}\nSyntaxError",
        )
        note = detector.after_step(step)

    assert note is not None
    assert "重复失败" in note


# —— 信号二：计划停滞 ——


def test_incomplete_plan_that_never_moves_fires_once_per_window() -> None:
    detector = DriftDetector()
    plan = [("读入口文件", "in_progress"), ("改解析逻辑", "pending")]
    detector.record_plan(plan, step=1)

    fired = [step for step in range(2, 14) if detector.after_step(step)]

    # 第 7 步（停滞满 6 步）报一次，第 13 步再报一次。
    assert fired == [7, 13]


def test_plan_progress_resets_the_clock() -> None:
    detector = DriftDetector()
    detector.record_plan([("a", "pending"), ("b", "pending")], step=1)
    # 第 5 步完成了一项：这是真推进，计时从这一步重来。
    detector.record_plan([("a", "completed"), ("b", "pending")], step=5)

    assert detector.after_step(6) is None
    assert detector.after_step(11) is not None


def test_completed_plan_never_nags() -> None:
    detector = DriftDetector()
    detector.record_plan([("a", "completed"), ("b", "completed")], step=1)

    assert all(detector.after_step(step) is None for step in range(2, 20))


def test_without_a_plan_there_is_nothing_to_stall() -> None:
    """没写计划不是漂移。对着"没立计划"报"计划停滞"只会让人觉得它在瞎报。"""
    detector = DriftDetector()

    assert all(detector.after_step(step) is None for step in range(1, 20))


def test_both_signals_can_fire_in_the_same_step() -> None:
    detector = DriftDetector()
    detector.record_plan([("a", "in_progress")], step=1)
    for step in (2, 3, 4):
        fail(detector, step=step)

    note = detector.after_step(7)

    assert note is not None
    assert "重复失败" in note and "没有推进" in note


# —— 接进 Agent：提醒必须真的进 prompt，而且只活一步 ——


class NoArgs(BaseModel):
    """没有参数的工具也要有个 model：schema 里缺 type 会被 provider 拒。"""


class Harness:
    def __init__(self, tmp_path: Path, script: Sequence[Any]) -> None:
        self.tmp_path = tmp_path
        self.script = script
        self.bus_events: list[tuple[str, Any]] = []

    async def build(self) -> tuple[Agent, FakeLlm, SessionLog]:
        clock = FrozenClock(start=START)
        log = await SessionLog.create(
            JsonlStore(self.tmp_path / "sessions"),
            clock,
            session_id=new_session_id(),
            cwd=str(self.tmp_path),
        )
        fake = FakeLlm(self.script)
        llm = LlmRegistry()
        llm.register(fake, name="fake", make_default=SELECTION)

        execution = LocalExecution(Workspace(self.tmp_path))
        registry = ToolRegistry()
        registry.register(_failing_tool())
        executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=clock)
        bus = TypedEventBus()

        async def record(payload: Any) -> None:
            self.bus_events.append((EVENT_DRIFT, payload))

        bus.on(EVENT_DRIFT, record)
        agent = Agent(
            log=log,
            llm=llm,
            executor=executor,
            bus=bus,
            selection=SELECTION,
            clock=clock,
            config=AgentConfig(
                max_steps=10,
                retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
            ),
            services={"execution": execution},
        )
        return agent, fake, log


def _failing_tool() -> ToolDefinition:
    async def handler(ctx: ToolContext, args: NoArgs) -> ToolOutcome:
        return ToolOutcome(content=BOOM, is_error=True, code="TOOL_FAILED")

    return ToolDefinition(
        name="broken",
        description="always fails",
        args_model=NoArgs,
        handler=handler,
        danger=DangerLevel.READ,
        concurrency_safe=True,
    )


async def test_note_enters_the_prompt_and_disappears_next_step(tmp_path: Path) -> None:
    """提醒必须落到**模型看得到的地方**，而且只出现一步。

    常驻的提醒等于第二条规则，模型很快学会无视；只活一步，它才是一次事件。
    """
    call = tool_stream([("c1", "broken", {})])
    harness = Harness(tmp_path, [call, call, call, call, text_stream("我停了")])
    agent, fake, log = await harness.build()

    agent.send("跑测试")
    await agent.run_turn()

    systems = [request.messages[0].text for request in fake.requests]
    # 前 3 步在攒计数，第 4 步（第 3 次失败之后）才该出现。
    assert "重复失败" not in systems[2]
    assert "重复失败" in systems[3]
    # 第 4 次失败把计数推到 4，不在阈值点上——提醒必须消失。
    assert "重复失败" not in systems[4]

    # 提醒是运行时观察，不进对话日志：否则导出的对话里会多出一句没人说过的话。
    assert all(event.type.value != "drift" for event in log.events)

    # 但用户必须能看到它——否则模型被纠正了，人却以为一切正常。
    assert [payload.code for _, payload in harness.bus_events] == ["repeat_failure"]
    assert "重复失败" in harness.bus_events[0][1].text
