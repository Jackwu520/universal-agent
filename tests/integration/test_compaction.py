"""上下文压缩的契约测试。

四个会静默坏掉的地方：

1. **不触发**：阈值判断错了，长会话永远压不动，而一切看起来正常，只是越来越慢越来越贵；
2. **压缩区间切在工具对上**：下一次请求直接 400，报错说引用了不存在的 tool_call_id；
3. **摘要失败却遮蔽了原文**：历史被删了还假装压过——这是最坏的一种，因为它不报错；
4. **遮蔽不持久**：进程一重启，被压掉的旧消息全回来，上下文又爆了。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.context.builder.builder import group_units
from universal_agent.agent.context.builder.compact import Compactor
from universal_agent.agent.context.session.events import (
    SessionEventType,
    SurfaceReplace,
    TurnEndReason,
)
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.context.session.surface import fold_surface, fold_surface_nodes
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
)
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
from universal_agent.agent.kernel.exceptions.errors import ErrorCode, LlmError
from universal_agent.agent.kernel.types.cancel import CancelCause
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentConfig
from universal_agent.extensions.capabilities.tools.definitions import build_default_tools
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="test-model")
START = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _no_retry() -> RetryPolicy:
    return RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0)


class Harness:
    """长历史 + 小预算：让压缩在几次 turn 内必然触发。"""

    def __init__(
        self,
        tmp_path: Path,
        script: list[object],
        *,
        max_chars: int = 2_000,
        history: int = 40,
        compaction: bool = True,
    ) -> None:
        self.tmp_path = tmp_path
        self.script = script
        self.max_chars = max_chars
        self.history = history
        self.compaction = compaction
        self.fake: FakeLlm | None = None
        self.log: SessionLog | None = None
        self.agent: Agent | None = None

    async def build(self) -> tuple[Agent, FakeLlm, SessionLog]:
        clock = FrozenClock(start=START)
        store = JsonlStore(self.tmp_path / "sessions")
        log = await SessionLog.create(
            store, clock, session_id=new_session_id(), cwd=str(self.tmp_path)
        )
        for index in range(self.history):
            log.user_message(f"第 {index} 个问题：" + "背景说明" * 20)
            log.assistant_message(
                AssistantMessage(content=[TextBlock(text=f"第 {index} 个回答：" + "细节" * 40)])
            )
        await log.flush(durable=True)

        fake = FakeLlm(self.script)
        llm = LlmRegistry()
        llm.register(fake, name="fake", make_default=SELECTION)

        execution = LocalExecution(Workspace(self.tmp_path))
        registry = ToolRegistry()
        registry.extend(build_default_tools(execution))
        executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=clock)

        agent = Agent(
            log=log,
            llm=llm,
            executor=executor,
            selection=SELECTION,
            clock=clock,
            config=AgentConfig(
                max_chars=self.max_chars,
                retry=_no_retry(),
                compaction=self.compaction,
                compact_at=0.6,
                compact_keep=0.2,
            ),
        )
        self.fake, self.log, self.agent = fake, log, agent
        return agent, fake, log


def compaction_events(log: SessionLog) -> list:
    return [event for event in log.events if event.type is SessionEventType.COMPACTION]


def trimmed_events(log: SessionLog) -> list:
    return [event for event in log.events if event.type is SessionEventType.CONTEXT_TRIMMED]


def visible_seqs(log: SessionLog) -> set[int]:
    return {seq for seq, _ in fold_surface_nodes(log.events)}


def assert_no_silent_loss(before: set[int], log: SessionLog) -> None:
    """**核心不变量**：从模型视野里消失的节点，必须有一条日志事件解释它。

    以前这个检查过不了，而且过不了的方式很隐蔽：`ContextBuilder` 超预算就把最早的
    几组 `pop` 掉，日志里仍然是 80 条，模型只看到 13 条，没有任何记录。于是
    "模型为什么忘了"这个问题永远无法回答——看起来就像它自己变笨了。

    现在唯一合法的消失方式是 `surface.replace`（压缩或裁剪）。这个 helper 把
    那句话变成可执行的断言。
    """
    shadowed: set[int] = set()
    for event in log.events:
        if isinstance(event.surface, SurfaceReplace):
            shadowed.update(range(event.surface.start_seq, event.surface.end_seq + 1))
    lost = before - visible_seqs(log) - shadowed
    assert lost == set(), f"这些节点无声消失了，日志里没有任何东西解释：{sorted(lost)}"


async def test_below_threshold_does_nothing(tmp_path: Path) -> None:
    """短会话不该付一次额外的 LLM 调用。脚本只有一个元素——多调一次就会抛。"""
    harness = Harness(tmp_path, [text_stream("好的")], max_chars=200_000, history=4)
    agent, fake, log = await harness.build()
    agent.send("继续")
    await agent.run_turn()

    assert compaction_events(log) == []
    assert fake.calls == 1


async def test_compaction_replaces_old_messages(tmp_path: Path) -> None:
    harness = Harness(tmp_path, [text_stream("摘要正文"), text_stream("好的")])
    agent, fake, log = await harness.build()
    before = visible_seqs(log)

    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    events = compaction_events(log)
    assert len(events) == 1
    payload = events[0].data
    assert payload["start_seq"] < payload["end_seq"]
    assert payload["before_chars"] > 0

    surface = fold_surface(log.events)
    assert len(surface) < len(before)
    # system 现在也入院了，所以 surface[0] 是规则、摘要排在其后。摘要要明确告诉
    # 模型"这不是用户新说的话"，否则它会把摘要当成新指令。
    assert surface[0].role == "system"
    assert "【上下文已压缩】" in surface[1].text
    assert_no_silent_loss(before, log)

    # 第一次调用是摘要，第二次才是本轮对话；后者看到的是压缩后的历史。
    assert fake.calls == 2
    assert "对话记录" in fake.requests[0].messages[0].text
    # 摘要请求也必须带会话 id：网关靠它路由，漏传的结果是 400——而压缩失败只会让
    # 上下文继续变长，不会让任何断言变红。这条断言就是防这个。
    assert fake.requests[0].session_id == agent.session_id
    seen = fake.requests[1].messages
    assert seen[0].role == "system"
    assert "【上下文已压缩】" in seen[1].text


async def test_compaction_never_splits_tool_pairs(tmp_path: Path) -> None:
    """历史里带一次工具往返：遮蔽区间不能落在 assistant(tool_calls) 与 tool 结果之间。"""
    harness = Harness(tmp_path, [text_stream("摘要正文"), text_stream("好")], history=6)
    agent, _fake, log = await harness.build()

    # 先把一段真实的工具往返写进日志（不跑 LLM），再补足够多的普通消息把总量顶过阈值。
    log.assistant_message(
        AssistantMessage(
            content=[
                TextBlock(text="我来看一下"),
                ToolCallBlock(id="c1", name="list_dir", arguments={"path": "."}),
            ]
        )
    )
    log.tool_result(
        ToolResultMessage(tool_call_id="c1", content=[TextBlock(text="src/\ntests/\n" * 40)])
    )
    for index in range(10):
        log.user_message(f"补充 {index}：" + "上下文" * 40)
        log.assistant_message(AssistantMessage(content=[TextBlock(text="收到" + "细节" * 60)]))
    await log.flush(durable=True)

    agent.send("继续")
    await agent.run_turn()

    nodes = fold_surface_nodes(log.events)
    for unit in group_units([message for _, message in nodes]):
        if unit[0].role == "assistant" and getattr(unit[0], "tool_calls", None):
            assert len(unit) > 1, "assistant(tool_calls) 被压缩切成了孤儿：请求会 400"
    # 每个 tool 结果都必须能找到它的调用者。
    call_ids = {
        call.id
        for _, message in nodes
        if isinstance(message, AssistantMessage)
        for call in message.tool_calls
    }
    for _, message in nodes:
        if message.role == "tool":
            assert message.tool_call_id in call_ids


async def test_summarizer_failure_keeps_history_intact(tmp_path: Path) -> None:
    """摘要失败 → 什么都不做。绝不能出现"遮蔽了但没有摘要"。"""
    harness = Harness(tmp_path, [LlmError("gateway down"), text_stream("好的")])
    agent, fake, log = await harness.build()
    before = visible_seqs(log)

    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert compaction_events(log) == []
    # 摘要没成，旧历史一条都不能少；这一轮照常：用户的话和回答都要在模型视野里。
    surface = [message.text for message in fold_surface(log.events)]
    assert "继续" in surface
    assert surface[-1] == "好的"
    assert_no_silent_loss(before, log)
    assert fake.calls == 2


async def test_low_gain_summary_is_discarded(tmp_path: Path) -> None:
    """摘要和原文差不多长时不要压：省不下 token，还把细节重写了一遍。"""
    harness = Harness(
        tmp_path,
        [text_stream("字" * 1_800), text_stream("好的")],
        history=12,
    )
    agent, fake, log = await harness.build()
    before = visible_seqs(log)

    agent.send("继续")
    await agent.run_turn()

    assert compaction_events(log) == []
    surface = [message.text for message in fold_surface(log.events)]
    assert "继续" in surface
    assert surface[-1] == "好的"
    assert_no_silent_loss(before, log)
    assert fake.calls == 2  # 试过一次，判断收益不足后放弃


async def test_summary_persists_across_reload(tmp_path: Path) -> None:
    """遮蔽是日志的一部分：重开进程后旧消息不能复活。"""
    harness = Harness(tmp_path, [text_stream("摘要正文"), text_stream("好")])
    agent, _, log = await harness.build()
    agent.send("继续")
    await agent.run_turn()
    expected = [message.text for message in fold_surface(log.events)]

    store = JsonlStore(tmp_path / "sessions")
    reloaded = await SessionLog.load(store, FrozenClock(start=START), log.session_id)
    assert [message.text for message in fold_surface(reloaded.events)] == expected
    assert expected[0] == reloaded.last_system_text()
    assert any("【上下文已压缩】" in text for text in expected)


async def test_cancel_during_summary_propagates(tmp_path: Path) -> None:
    """取消是 BaseException，不能被"摘要失败就跳过"的兜底吞掉。"""
    harness = Harness(tmp_path, [text_stream("摘要正文"), text_stream("好")])
    agent, _, log = await harness.build()
    agent.cancel(CancelCause.USER, reason="stop")
    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.ABORTED
    assert compaction_events(log) == []


# —— 纯函数层 ——


def _node(seq: int, message: object) -> tuple[int, object]:
    return (seq, message)


def test_plan_keeps_recent_units_and_boundaries() -> None:
    compactor = Compactor(threshold_chars=100, keep_chars=100)
    nodes = []
    for index in range(10):
        nodes.append((index * 2, _user(f"问题 {index} " + "x" * 60)))
    plan = compactor.plan(nodes)  # type: ignore[arg-type]
    assert plan is not None
    # 末尾 100 字符大约保留最后两条，区间必须从第一条开始。
    assert plan.start_seq == 0
    assert plan.end_seq < 18
    assert plan.units < 10


def test_plan_returns_none_when_too_short() -> None:
    compactor = Compactor(threshold_chars=10, keep_chars=10)
    assert compactor.plan([]) is None
    assert compactor.plan([(0, _user("短"))]) is None


def _user(text: str) -> UserMessage:
    return UserMessage(content=[TextBlock(text=text)])


def test_summarize_rejects_empty_summary() -> None:
    """空摘要等于"没压但遮了"，必须当作失败。"""
    import asyncio

    compactor = Compactor(threshold_chars=10, keep_chars=10)
    fake = FakeLlm([text_stream("")])

    async def run() -> None:
        llm = LlmRegistry()
        llm.register(fake, name="fake", make_default=SELECTION)
        plan = compactor.plan([(0, _user("a" * 100)), (1, _user("b" * 100)), (2, _user("c"))])
        assert plan is not None
        with pytest.raises(Exception) as info:
            await compactor.summarize(plan, llm=llm, spec=llm.prepare(SELECTION))
        assert ErrorCode.COMPACT_FAILED in str(getattr(info.value, "code", ""))

    asyncio.run(run())


def test_tool_stream_history_is_not_compacted_into_orphans() -> None:
    """直接校验 plan 的边界落点：切点之前最后一组不能是 assistant(tool_calls)。"""
    from universal_agent.agent.intelligence.contracts.types import ToolCallBlock, ToolResultMessage

    compactor = Compactor(threshold_chars=50, keep_chars=10)
    nodes = [
        (0, _user("q" * 100)),
        (1, AssistantMessage(content=[ToolCallBlock(id="c1", name="x", arguments={})])),
        (2, ToolResultMessage(tool_call_id="c1", content=[TextBlock(text="r" * 100)])),
        (3, _user("q2" * 100)),
        (4, AssistantMessage(content=[TextBlock(text="a" * 100)])),
    ]
    plan = compactor.plan(nodes)  # type: ignore[arg-type]
    assert plan is not None
    # 区间必须覆盖整个工具组：end_seq 不能停在 1（那会留下无主的结果）。
    assert not (plan.end_seq == 1)
    assert plan.start_seq == 0

