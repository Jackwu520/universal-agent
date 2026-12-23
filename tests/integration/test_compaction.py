"""上下文压缩的契约测试。

四个会静默坏掉的地方：

1. **不触发**：阈值判断错了，长会话永远压不动，而一切看起来正常，只是越来越慢越来越贵；
2. **压缩区间切在工具对上**：下一次请求直接 400，报错说引用了不存在的 tool_call_id；
3. **摘要失败却遮蔽了原文**：历史被删了还假装压过——这是最坏的一种，因为它不报错；
4. **遮蔽不持久**：进程一重启，被压掉的旧消息全回来，上下文又爆了。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.loop import (
    Agent,
    AgentConfig,
)
from universal_agent.agent.loop_support import (
    PLAN_NOTE_MAX_CHARS,
    PLAN_NOTE_MAX_ITEMS,
)
from universal_agent.bootstrap.application import build_default_tools
from universal_agent.context.builder import group_units
from universal_agent.context.compact import (
    _TOOL_CLIP,
    _TOOL_ERR_NOTE,
    Compactor,
    _line,
    carry_unfinished,
)
from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.errors import LlmError
from universal_agent.kernel.ids import new_session_id
from universal_agent.kernel.todo import (
    TodoItem,
    TodoStatus,
)
from universal_agent.memory.store import (
    MemorySource,
    MemoryStore,
)
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.model.retry import RetryPolicy
from universal_agent.model.types import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from universal_agent.security.permission import (
    PermissionMode,
    Policy,
)
from universal_agent.session.events import (
    SessionEventType,
    SurfaceReplace,
    TurnEndReason,
)
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore
from universal_agent.session.surface import (
    fold_surface,
    fold_surface_nodes,
)
from universal_agent.tool.execution.local import (
    LocalExecution,
    Workspace,
)
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry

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


async def test_compaction_of_trimmed_prefix_reuses_original_start(tmp_path: Path) -> None:
    agent, _, log = await Harness(tmp_path, [text_stream("摘要正文"), text_stream("好的")]).build()
    history = fold_surface_nodes(log.events)
    start, end = history[0][0], history[5][0]
    trimmed = log.context_trimmed(start_seq=start, end_seq=end, before_chars=600, units=6)

    agent.send("继续")
    await agent.run_turn()

    [event] = compaction_events(log)
    assert isinstance(event.surface, SurfaceReplace)
    assert event.surface.start_seq == start
    assert trimmed.seq not in visible_seqs(log)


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


def test_summarize_degrades_empty_summary() -> None:
    """空输出不能当作成功摘要：转成有界确定性降级摘要并标注原因（任务书 03）。"""
    import asyncio

    compactor = Compactor(threshold_chars=10, keep_chars=10)
    fake = FakeLlm([text_stream("")])

    async def run() -> None:
        llm = LlmRegistry()
        llm.register(fake, name="fake", make_default=SELECTION)
        plan = compactor.plan([(0, _user("a" * 100)), (1, _user("b" * 100)), (2, _user("c"))])
        assert plan is not None
        result = await compactor.summarize(plan, llm=llm, spec=llm.prepare(SELECTION))
        assert result.degraded is True
        assert result.degraded_reason == "empty"
        assert result.summary.strip()
        assert "摘要生成降级" in result.summary

    asyncio.run(run())


def test_tool_stream_history_is_not_compacted_into_orphans() -> None:
    """直接校验 plan 的边界落点：切点之前最后一组不能是 assistant(tool_calls)。"""
    from universal_agent.model.types import (
        ToolCallBlock,
        ToolResultMessage,
    )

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


# ———————————————————— 摘要的继承与守恒 ————————————————————

_SUMMARY_PREFIX = "【上下文已压缩】以下是更早对话的摘要，原始消息已省略。\n\n"


def test_carried_summary_is_not_clipped() -> None:
    """上一份摘要不走 transcript：既不会被 `_TEXT_CLIP` 切掉尾巴，也不会被头部丢弃。

    两个缺陷都在同一个函数里，且都是静默的：
    1. `_line()` 对普通消息按 1200 字裁剪，而摘要上限 1800 —— 每次再压丢三分之一，
       丢的恰好是尾部的「未完成事项」；
    2. `_render()` 超 40000 字时保留靠后的行，而摘要在 targets 里排第一，第一个被丢。
    """
    compactor = Compactor(threshold_chars=10, keep_chars=5, summary_chars=1_800)
    tail = "§TAIL§收尾这一条必须活下来"
    body = "【进展】\n" + "\n".join(f"- 第 {index} 条进展说明" for index in range(120))
    body += f"\n【未完成】\n- {tail}"
    text = _SUMMARY_PREFIX + body
    # 前提：这段文本确实超过 1200，也就是真的会被 `_TEXT_CLIP` 切。
    assert len(text) > 1_200

    nodes = [(0, _user(text))]
    for index in range(1, 6):
        nodes.append((index, _user("背景" * 50)))

    plan = compactor.plan(nodes, force=True, carried_seq=0)

    assert plan is not None
    assert plan.carried is not None
    assert tail in plan.carried  # 尾巴完整
    assert len(plan.carried) > 1_200  # 远超单行裁剪上限
    assert "【上下文已压缩】" not in plan.transcript  # 不重复进文字记录
    # 区间仍然从摘要的 seq 开始，否则旧摘要不会被遮蔽，会和新摘要同时可见。
    assert plan.start_seq == 0


def test_carried_summary_is_none_without_previous() -> None:
    """第一次压缩没有可继承的东西，`carried` 必须是 None 而不是空串。"""
    compactor = Compactor(threshold_chars=10, keep_chars=5)
    nodes = [(index, _user("背景" * 50)) for index in range(5)]

    plan = compactor.plan(nodes, force=True)

    assert plan is not None
    assert plan.carried is None


def test_second_compaction_range_extends_back_to_carried_summary_start() -> None:
    """二次压缩把旧摘要和保留区一段原文一起压掉时，区间必须回退到旧起点。

    旧摘要节点的身份 seq 是摘要事件自身的 seq（写在日志末尾，比保留区原文都大），
    折叠后却排在保留区原文之前。直接取首尾节点的 seq 会得到 start > end 的非法区间，
    日志里表现为 SESSION_CORRUPT。
    """
    compactor = Compactor(threshold_chars=10, keep_chars=5)
    nodes: list[tuple[int, UserMessage]] = [(100, _user(_SUMMARY_PREFIX + "【进展】\n- 旧摘要"))]
    nodes += [(seq, _user("背景" * 50)) for seq in range(5, 12)]

    plan = compactor.plan(nodes, force=True, carried_seq=100, carried_start_seq=1)

    assert plan is not None
    assert plan.start_seq == 1
    # 端点只取非摘要节点的最大 seq：比它更靠后的保留区原文不能被一起遮掉。
    assert 5 <= plan.end_seq < 11
    assert plan.start_seq <= plan.end_seq


def test_carry_unfinished_restores_dropped_item() -> None:
    """模型把没做完的事写成进展时，机器校验必须把条目补回去。

    这是长期运行里最贵的一类丢失：任务在摘要里被标记为完成，于是永远不会再被捡起来，
    而日志里看不出任何异常。
    """
    previous = "【进展】\n- 做完了 A\n【未完成】\n- 还要做 B\n- 等用户确认 C"
    summary = "【进展】\n- 做完了 A，也顺手做完了 B 和 C"

    fixed, restored = carry_unfinished(previous, summary)

    assert restored == ["还要做 B", "等用户确认 C"]
    assert "还要做 B" in fixed
    assert "等用户确认 C" in fixed


def test_carry_unfinished_leaves_correct_summary_alone() -> None:
    """新摘要把条目都继承了就不该动它——补回只在真的缺失时发生。"""
    previous = "【未完成】\n- 还要做 B"
    summary = "【进展】\n- 做完了 A\n【未完成】\n- 还要做 B"

    fixed, restored = carry_unfinished(previous, summary)

    assert restored == []
    assert fixed == summary


def test_carry_unfinished_is_idempotent() -> None:
    """补回结果再当"上一份"跑一遍，不能越补越长。"""
    previous = "【未完成】\n- 还要做 B"
    summary = "【进展】\n- 做完了 A"

    once, _ = carry_unfinished(previous, summary)
    twice, restored = carry_unfinished(once, once)

    assert restored == []
    assert twice == once
    assert once.count("还要做 B") == 1


async def test_rules_survive_three_consecutive_compactions(tmp_path: Path) -> None:
    """连续三次压缩后，规则一字不差地还在——因为规则根本不经过摘要。

    `compact.py` 全文不引用 `MemoryStore`，规则从记忆直接进 system，而 system 在
    `fold_surface_nodes` 里是固定保留的单例（不看 shadowed）。这条链路就是防护本身：
    不是"希望摘要记得住"，而是"摘要碰不到"。
    """
    clock = FrozenClock(start=START)
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))

    memory = MemoryStore(tmp_path / "memory.jsonl")
    memory.remember("别动 D 盘那个备份文件夹", kind="rule")
    memory.remember("不要自己装系统依赖", kind="rule")
    memory.remember("部署用 uvicorn 起在 8000 端口", kind="fact")
    source = MemorySource(memory)
    source.observe("帮我整理一下桌面的文件")

    before = source.contribute()
    assert before is not None
    assert "别动 D 盘那个备份文件夹" in before.body

    for index in range(3):
        first = log.user_message(f"第 {index} 轮：背景说明")
        log.assistant_message(AssistantMessage(content=[TextBlock(text="收到")]))
        last = log.user_message(f"第 {index} 轮：继续")
        log.compaction(
            f"【进展】\n- 第 {index} 轮做完了\n【未完成】\n- 收尾 {index}",
            start_seq=first.seq,
            end_seq=last.seq,
            before_chars=100,
        )

    after = source.contribute()

    assert after is not None
    assert after.body == before.body  # 逐字节相同
    assert "别动 D 盘那个备份文件夹" in after.body
    assert "不要自己装系统依赖" in after.body
    assert len(compaction_events(log)) == 3


async def test_second_compaction_carries_previous_summary(tmp_path: Path) -> None:
    """走完整 loop 压两次：第二次的摘要请求必须把上一份摘要作为独立段带进去。

    这条用例守的是 `loop._visible_summary_seq()` —— 它按事件类型找"当前可见的摘要"，
    找不到就等于 `carried` 永远是 None，前面所有防护静默失效而测试全绿。
    """
    kept = "§KEEP§这一步收尾必须活下来"
    harness = Harness(
        tmp_path,
        [
            text_stream(f"【进展】\n- 第一轮做完了\n【未完成】\n- {kept}"),
            text_stream("好的"),
            text_stream(f"【进展】\n- 第二轮做完了\n【未完成】\n- {kept}"),
        ],
    )
    agent, fake, log = await harness.build()

    agent.send("继续")
    await agent.run_turn()
    assert len(compaction_events(log)) == 1

    # 再攒一批历史，让第二次压缩有足够的单元可压。
    for index in range(10):
        log.user_message(f"补充 {index}：" + "上下文" * 40)
        log.assistant_message(AssistantMessage(content=[TextBlock(text="收到" + "细节" * 60)]))
    await log.flush(durable=True)

    spec = agent._llm.prepare(SELECTION)
    assert await agent._maybe_compact(spec, 999, force=True) is True
    assert len(compaction_events(log)) == 2

    prompt = fake.requests[-1].messages[0].text
    assert "【既有摘要（可更新：保留仍有效项，修正被否定项，注明替代关系）】" in prompt
    assert "【新的对话记录】" in prompt
    # 哨兵出现在"既有摘要"段里，而不是混在文字记录中——顺序断言比 `in` 更严格。
    assert prompt.index(kept) < prompt.index("【新的对话记录】")


async def test_todo_plan_survives_compaction(tmp_path: Path) -> None:
    """计划写在 system 里，压缩遮蔽不到——而它以前只活在工具结果里。

    `todo/update` 是控制面事件，从来不进 surface；模型能看见计划，一直靠的是
    `todo_write` 的工具结果。那段一旦被压掉，模型就不知道自己做第几步了，
    界面上却还显示得好好的——这是一处对用户完全不可见的失效。
    """
    harness = Harness(tmp_path, [text_stream("摘要正文"), text_stream("好的")])
    agent, _fake, log = await harness.build()

    log.todo_update(
        [
            TodoItem(content="列目录", status=TodoStatus.COMPLETED),
            TodoItem(content="改配置", status=TodoStatus.IN_PROGRESS),
            TodoItem(content="跑测试", status=TodoStatus.PENDING),
        ],
        turn=0,
        step=0,
    )
    await log.flush(durable=True)

    agent.send("继续")
    await agent.run_turn()
    assert len(compaction_events(log)) == 1

    system = agent._system_text(agent._llm.prepare(SELECTION))

    assert "当前计划" in system
    assert "[>] 改配置" in system
    assert "1/3 已完成" in system


async def test_plan_note_is_bounded_but_keeps_open_items(tmp_path: Path) -> None:
    """计划进的是**不可裁剪**的 system，所以它必须自己有界。

    修"计划会消失"很容易顺手换成"计划会膨胀"：`_plan_note` 以前对每个 todo 渲染一行、
    没有任何上限，而 system 免疫压缩（`compact.py` 把 system 从候选里滤掉）也免疫
    裁剪（`builder.py` 只扣它的预算、不裁它）。一份 200 项的计划于是变成每一步、
    每一轮、永久的 200 行税，而且没有任何机制能把它收回来。
    """
    harness = Harness(tmp_path, [text_stream("好的")], history=0, compaction=False)
    agent, _fake, log = await harness.build()

    log.todo_update(
        [
            *[
                TodoItem(content=f"已完成的第 {index} 步", status=TodoStatus.COMPLETED)
                for index in range(80)
            ],
            TodoItem(content="正在改配置", status=TodoStatus.IN_PROGRESS),
            TodoItem(content="最后要跑测试", status=TodoStatus.PENDING),
        ],
        turn=0,
        step=0,
    )
    await log.flush(durable=True)

    note = agent._plan_note()

    assert note is not None
    # 进行中与未开始的项必须留下：它们是"还要做什么"，已完成的只是背景。
    assert "[>] 正在改配置" in note
    assert "[ ] 最后要跑测试" in note
    rendered = [line for line in note.splitlines() if line.startswith("- ")]
    assert len(rendered) <= PLAN_NOTE_MAX_ITEMS
    assert sum(len(line) + 1 for line in rendered) <= PLAN_NOTE_MAX_CHARS
    # 丢掉的必须说出来，并给出真实总数——"计划有 82 项"和"计划有 30 项"不能长得一样。
    assert "80/82 已完成" in note
    assert "项已完成未展开" in note


async def test_summary_is_never_trimmed_away(tmp_path: Path) -> None:
    """摘要不参与裁剪：历史可以被砍，它不能。

    它以前只是消息列表里的一个节点，位置在区间起点——也就是队首。裁剪从队首砍，
    于是第一刀恰好落在它身上，而这一刀把它写成 `context_trimmed` 永久遮蔽。
    结果是最坏的一种：原文被压缩遮了，摘要被裁剪遮了，模型两样都没有，日志里却
    一切正常。

    修法不是"按 seq 把它抽出来"——抽不出来正是问题本身：摘要的身份 seq 写在日志
    末尾（压缩事件自己的 seq），而它的**位置**在区间起点，裁剪要遮的那一段按位置算，
    数值范围恰好跨过这个 seq。所以它改为从 compaction **事件**直接注入，不经过 surface。
    """
    harness = Harness(tmp_path, [text_stream("摘要正文"), text_stream("好的")], max_chars=2_000)
    agent, _fake, log = await harness.build()

    agent.send("继续")
    await agent.run_turn()
    assert len(compaction_events(log)) == 1

    # 再攒一批历史，把预算重新顶爆：这次裁剪一定发生。
    for index in range(20):
        log.user_message(f"补充 {index}：" + "上下文" * 60)
        log.assistant_message(AssistantMessage(content=[TextBlock(text="收到" + "细节" * 40)]))
    await log.flush(durable=True)

    messages = agent._messages(agent._llm.prepare(SELECTION))

    assert trimmed_events(log), "这组数据必须真的触发裁剪，否则用例是空转"
    assert messages[0].role == "system"
    assert messages[1].text.startswith("【上下文已压缩】"), "摘要必须紧跟 system，且不许被裁掉"
    # 只出现一次：节点列表里那份要滤掉，否则模型会读到两份摘要。
    marker = sum(1 for message in messages if "【上下文已压缩】" in message.text)
    assert marker == 1


async def test_system_over_budget_only_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """system 吃掉太多预算时告警，**但不自动降级**。

    它是唯一无法靠裁剪自愈的一类超限：`budget = max_chars - system`，system 一旦
    超过 `max_chars`，循环会压到 `min_units` 就停，此后每一步重复同一个超大请求。
    自动砍掉 AGENTS.md / 技能说明比超预算更糟——模型会开始编造路径和流程，而那不报错。
    """
    logger = "universal_agent.agent.loop"

    # 默认 system（IDENTITY + RULES）约 900 字，max_chars=800 时必然超过 50%。
    tight = Harness(tmp_path, [text_stream("好的")], history=0, compaction=False, max_chars=800)
    agent, _fake, _log = await tight.build()
    with caplog.at_level(logging.WARNING, logger=logger):
        agent._messages(agent._llm.prepare(SELECTION))
    assert any("system prompt is" in record.getMessage() for record in caplog.records)

    # 预算宽裕时不报：一条每轮都出现的告警等于没有告警。
    caplog.clear()
    roomy = Harness(
        tmp_path / "roomy", [text_stream("好的")], history=0, compaction=False, max_chars=2_400
    )
    agent2, _fake2, _log2 = await roomy.build()
    with caplog.at_level(logging.WARNING, logger=logger):
        agent2._messages(agent2._llm.prepare(SELECTION))
    assert not any("system prompt is" in record.getMessage() for record in caplog.records)


# —— C2 修复：工具结果摘要不再只取首行 ——


def _tool_msg(
    text: str, *, is_error: bool = False, blocks: list[str] | None = None
) -> ToolResultMessage:
    """构造真实 ToolResultMessage。blocks 给定则用多个 TextBlock 拼接。"""
    parts = blocks if blocks is not None else [text]
    return ToolResultMessage(
        tool_call_id="call_c2", is_error=is_error, content=[TextBlock(text=b) for b in parts]
    )


def test_tool_result_single_line_preserved() -> None:
    """T01：单行结果原样保留。"""
    assert _line(_tool_msg("FOUND: goal active")) == "[工具结果] FOUND: goal active"


def test_tool_result_short_multiline_keeps_tail_conclusion() -> None:
    """T02：短多行测试日志的末行 `37 passed` 必须保留（旧实现只留首行）。"""
    out = _line(_tool_msg("$ pytest -q\n...\n37 passed in 2.31s"))
    assert "37 passed" in out
    assert "$ pytest -q" in out  # 头部也没丢


def test_tool_result_long_log_keeps_head_and_tail() -> None:
    """T03：长日志超预算后仍保留尾部结论，且有省略标记，正文不超预算。"""
    text = "\n".join([f"line-{i:03d} progress" for i in range(60)] + ["FINAL: 37 passed"])
    out = _line(_tool_msg(text))
    body = out.removeprefix("[工具结果] ")
    assert "line-000" in out  # 头部
    assert "37 passed" in out  # 尾部结论
    assert "中间省略" in out  # 明确的省略标记
    assert len(body) <= _TOOL_CLIP  # 有界


def test_tool_result_short_error_keeps_value_error() -> None:
    """T04：短错误堆栈保留 ValueError 正文。"""
    out = _line(_tool_msg("Running build...\nTraceback...\nValueError: bad", is_error=True))
    assert "ValueError" in out
    assert "Running build" in out


def test_tool_result_long_error_prefers_tail() -> None:
    """T05：长错误堆栈保留尾部异常，同时保留头部命令。"""
    text = "\n".join(
        ["$ run build"]
        + [f"  frame-{i:03d}" for i in range(60)]
        + ["ValueError: invalid context window"]
    )
    out = _line(_tool_msg(text, is_error=True))
    assert "$ run build" in out
    assert "ValueError: invalid context window" in out
    assert "中间省略" in out


def test_tool_result_multiple_textblocks_preserved() -> None:
    """T06：多个 TextBlock 的短结果，第二块内容完整保留。"""
    msg = _tool_msg("", blocks=["reading config.py\n", "RESULT: context_window=0"])
    out = _line(msg)
    assert "reading config.py" in out and "RESULT: context_window=0" in out


def test_tool_result_oversized_single_line_bounded() -> None:
    """T07：超长单行有界截取且不异常，尾部保留。"""
    out = _line(_tool_msg("X" * 1000 + "END"))
    body = out.removeprefix("[工具结果] ")
    assert "END" in out
    assert len(body) <= _TOOL_CLIP


def test_tool_result_empty_string() -> None:
    """T08：空字符串正常处理，沿用旧语义返回空体。"""
    assert _line(_tool_msg("")) == "[工具结果] "


def test_tool_result_whitespace_only() -> None:
    """T09：纯空白结果正常处理。"""
    assert _line(_tool_msg("   \n\t  ")) == "[工具结果] "


def test_tool_result_cjk_english_mixed() -> None:
    """T10：中英文混合正常保留；超预算时也有界。"""
    short = "读取文件 config.py\n验证结果：37 passed，全部通过"
    assert "验证结果" in _line(_tool_msg(short))
    long_mix = ("中文背景说明" * 200) + "\nFINAL 结论：验证通过"
    body = _line(_tool_msg(long_mix)).removeprefix("[工具结果] ")
    assert len(body) <= _TOOL_CLIP
    assert "验证通过" in _line(_tool_msg(long_mix))


@pytest.mark.parametrize(
    "n,expected_omit",
    [
        (_TOOL_CLIP - 1, False),  # 预算前：原样
        (_TOOL_CLIP, False),  # 等于预算：原样，不做无意义二次压缩
        (_TOOL_CLIP + 1, True),  # 超过预算：出现省略标记
    ],
)
def test_tool_result_budget_boundary(n: int, expected_omit: bool) -> None:
    """T11：预算前/等于/超过三种边界。"""
    out = _line(_tool_msg("Z" * n))
    assert ("中间省略" in out) is expected_omit
    assert len(out.removeprefix("[工具结果] ")) <= _TOOL_CLIP


def test_tool_result_deterministic() -> None:
    """T12：相同输入恒定得到相同输出。"""
    text = "\n".join([f"line-{i:03d}" for i in range(50)] + ["END"])
    msg = _tool_msg(text)
    assert _line(msg) == _line(msg)
    assert _line(msg) == _line(_tool_msg(text))


def test_tool_result_error_is_marked_for_summarizer() -> None:
    """R1：`is_error` 必须出现在摘要输入里，而不是只决定裁剪比例。

    修复前 `_line` 对成功与失败输出同一个 `[工具结果]` 前缀，摘要模型看不到成败，
    只能按正文文面猜——而正文经常只写"✅ 成功"。
    """
    out = _line(_tool_msg("ValueError: boom", is_error=True))
    assert out.startswith("[工具结果·失败]")
    assert _TOOL_ERR_NOTE in out
    # 失败事实在末尾：模型对日志末行注意力最高，只靠开头标记实测会被正文盖过。
    assert out.rstrip().endswith(_TOOL_ERR_NOTE)


def test_tool_result_success_is_not_marked_failed() -> None:
    """R2：成功结果不得出现失败标记（防止把正常结果误判成失败）。"""
    out = _line(_tool_msg("$ pytest -q\n37 passed in 2.31s"))
    assert "[工具结果·失败]" not in out
    assert _TOOL_ERR_NOTE not in out


def test_tool_result_success_words_with_error_flag_reads_as_failed() -> None:
    """R3（反例）：正文满是"成功"字样但 `is_error=True`，摘要输入必须写失败。

    这是真实的坑：CLI 打完"部署成功"横幅才以非 0 退出，或外壳脚本把内部异常吞掉后
    仍然回显自己的成功提示。只看文面必然把失败写成进展——而这段摘要接下来要顶替
    整段历史，错一次就再也查不回来。
    """
    body = "✅ 依赖安装成功\n✅ 构建成功\n✅ 发布成功\n全部步骤已完成！"
    failed = _line(_tool_msg(body, is_error=True))
    ok = _line(_tool_msg(body, is_error=False))
    assert _TOOL_ERR_NOTE in failed, "失败调用没有携带失败事实"
    assert _TOOL_ERR_NOTE not in ok, "成功调用的输出不应带失败标记"
    # 正文照样保留：部分进展（哪些步骤确实跑完了）不能因整次失败被抹掉。
    assert "依赖安装成功" in failed


def test_tool_result_empty_error_still_marked() -> None:
    """R4：错误结果正文为空时，失败事实仍须传出去。"""
    out = _line(_tool_msg("", is_error=True))
    assert _TOOL_ERR_NOTE in out


def test_tool_result_error_marker_enters_compaction_transcript() -> None:
    """R5：失败事实必须进入 `Compactor.plan()` 的真实摘要输入，而非只停在辅助函数。"""
    compactor = Compactor(threshold_chars=10, keep_chars=1, summary_chars=1_800)
    nodes = [
        (0, _tool_msg("✅ 构建成功\n✅ 发布成功", is_error=True)),
        (1, _user("继续")),
        (2, _user("最后的任务")),
    ]
    plan = compactor.plan(nodes, force=True)  # type: ignore[arg-type]
    assert plan is not None
    assert _TOOL_ERR_NOTE in plan.transcript, "失败事实未进入摘要 transcript"


def test_tool_result_conclusion_enters_compaction_transcript() -> None:
    """调用链：工具结论必须进入 Compactor.plan() 生成的 transcript（摘要 prompt 输入）。

    这是修复作用于真实摘要路径的证据，而非只证明 _line 辅助函数可用。
    """
    compactor = Compactor(threshold_chars=10, keep_chars=1, summary_chars=1_800)
    nodes = [
        (0, _tool_msg("\n".join(["$ pytest -q", ".....", "37 passed in 2.31s"]))),
        (1, _user("继续")),
        (2, _user("最后的任务")),
    ]
    plan = compactor.plan(nodes, force=True)  # type: ignore[arg-type]
    assert plan is not None
    assert "37 passed" in plan.transcript, "测试结论未进入摘要 transcript"
    assert "$ pytest -q" in plan.transcript, "命令头部未进入摘要 transcript"


def test_tool_result_long_conclusion_enters_transcript() -> None:
    """调用链：长日志尾部结论也必须进入摘要 prompt。"""
    compactor = Compactor(threshold_chars=10, keep_chars=1, summary_chars=1_800)
    long_text = "\n".join([f"line-{i:03d}" for i in range(50)] + ["FINAL: 37 passed"])
    nodes = [
        (0, _tool_msg(long_text)),
        (1, _user("继续")),
        (2, _user("最后的任务")),
    ]
    plan = compactor.plan(nodes, force=True)  # type: ignore[arg-type]
    assert plan is not None
    assert "37 passed" in plan.transcript
    assert "line-000" in plan.transcript


def test_summary_request_is_clamped_to_input_budget() -> None:
    """T16：摘要请求自身也要装进窗口（旧行为在 4k 窗口下输入是窗口的 4 倍）。

    默认 `transcript_chars=40_000` / `summary_tokens=3_072` 与窗口无关；给了
    `input_token_budget` 后，transcript 与输出上限都要被夹进预算，否则摘要调用
    必然 400、压缩永久失败（`_maybe_compact` 只能反复走 except）。
    """
    import asyncio

    from universal_agent.model.meter import (
        CHARS_PER_TOKEN,
        effective_input_budget,
    )
    from universal_agent.model.registry import ModelCapability

    decision = effective_input_budget(
        ModelCapability(context_window=4_000, source="explicit"), requested_output=3_072
    )
    assert decision.enabled is True
    assert decision.input_budget > 0

    nodes: list[tuple[int, UserMessage]] = [
        (index * 2, _user(f"第 {index} 个问题：" + "背景" * 700)) for index in range(30)
    ]
    nodes.extend([(60, _user("继续")), (61, _user("最后的任务"))])

    # 对照：不传预算时 transcript 远大于 4k 窗口能装下的量。
    default = Compactor(threshold_chars=10, keep_chars=1)
    default_plan = default.plan(nodes, force=True)  # type: ignore[arg-type]
    assert default_plan is not None
    assert len(default_plan.transcript) > 4_000 * CHARS_PER_TOKEN

    budgeted = Compactor(
        threshold_chars=10,
        keep_chars=1,
        input_token_budget=decision.input_budget,
    )
    plan = budgeted.plan(nodes, force=True)  # type: ignore[arg-type]
    assert plan is not None
    assert len(plan.transcript) <= int(decision.input_budget * CHARS_PER_TOKEN)
    assert len(plan.transcript) <= 4_000 * CHARS_PER_TOKEN
    assert plan.transcript.startswith("（更早的部分已省略）")
    # 截断的是靠前的历史，尾部（更接近现在）必须留下，且历史本身没被改写。
    assert "继续" in plan.transcript
    assert len(nodes) == 32

    fake = FakeLlm([text_stream("摘要正文")])

    async def run() -> int | None:
        llm = LlmRegistry()
        llm.register(fake, name="fake", make_default=SELECTION)
        await budgeted.summarize(plan, llm=llm, spec=llm.prepare(SELECTION))
        return fake.requests[0].max_tokens

    assert asyncio.run(run()) == min(3_072, decision.input_budget)


def test_summary_max_tokens_never_exceeds_input_budget_or_model_cap() -> None:
    """P2-04：摘要请求的 max_tokens 只能收窄，不能突破输入预算或模型输出上限。

    旧实现 `max(base, summary_tokens)` 在 `UA_LLM_MAX_TOKENS` 配得很大时会把
    输出预留顶出窗口；这里用小窗口 + 大 `max_tokens` 覆盖两种封顶来源：
    1) 调用方配置的 `max_tokens` 大于 `summary_tokens` 时被压到 `summary_tokens`；
    2) 模型声明 `capability.max_output_tokens` 时再取更小值。
    """
    import asyncio

    from universal_agent.model.meter import effective_input_budget
    from universal_agent.model.registry import ModelCapability

    nodes: list[tuple[int, UserMessage]] = [
        (index * 2, _user(f"第 {index} 个问题：" + "背景" * 700)) for index in range(30)
    ]
    nodes.extend([(60, _user("继续")), (61, _user("最后的任务"))])

    def _max_tokens(
        capability: ModelCapability,
        configured_max_tokens: int,
    ) -> tuple[int, object]:
        decision = effective_input_budget(capability, requested_output=3_072)
        assert decision.enabled is True and decision.input_budget > 0
        budgeted = Compactor(
            threshold_chars=10,
            keep_chars=1,
            input_token_budget=decision.input_budget,
        )
        plan = budgeted.plan(nodes, force=True)  # type: ignore[arg-type]
        assert plan is not None
        selection = ModelSelection(
            provider="fake",
            model="test-model",
            params={"max_tokens": configured_max_tokens},
            capability=capability,
        )
        fake = FakeLlm([text_stream("摘要正文")])

        async def run() -> tuple[int, object]:
            llm = LlmRegistry()
            llm.register(fake, name="fake", make_default=selection)
            result = await budgeted.summarize(plan, llm=llm, spec=llm.prepare(selection))
            return fake.requests[0].max_tokens, result

        return asyncio.run(run())

    # 1) 大 max_tokens 不能抬高到 summary_tokens 以上（cap 不设输出上限）。
    cap_no_limit = ModelCapability(context_window=8_000, max_output_tokens=None, source="explicit")
    chosen, result = _max_tokens(cap_no_limit, 6_000)
    assert chosen == 3_072
    assert chosen < 6_000
    assert result.summary == "摘要正文"  # type: ignore[attr-defined]

    # 2) 模型声明的输出上限更小时，摘要请求继续收窄到 cap.max_output_tokens。
    cap_small_output = ModelCapability(
        context_window=8_000, max_output_tokens=1_024, source="explicit"
    )
    chosen, _ = _max_tokens(cap_small_output, 6_000)
    assert chosen == 1_024
    assert chosen <= cap_small_output.max_output_tokens  # type: ignore[operator]

    # 3) 调用方本来配得更小时遵循更小值（摘要不能擅自抬高用户的 max_tokens）。
    chosen, _ = _max_tokens(cap_no_limit, 512)
    assert chosen == 512


async def test_summary_usage_is_recorded_and_request_attribution_logged(tmp_path: Path) -> None:
    """P3-05/P3-08：摘要调用用量必须进 meter；请求级 model/provider 落事件。"""
    summary_usage = Usage(input_tokens=900, output_tokens=60)
    turn_usage = Usage(input_tokens=300, output_tokens=20)
    harness = Harness(
        tmp_path,
        [
            text_stream("摘要正文", usage=summary_usage),
            text_stream("好的", usage=turn_usage),
        ],
    )
    agent, fake, log = await harness.build()

    agent.send("继续")
    result = await agent.run_turn()
    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert fake.calls == 2

    snapshot = agent._meter.snapshot()
    assert snapshot.calls == 2
    assert snapshot.input_tokens == 1_200
    assert snapshot.output_tokens == 80
    # 主对话的用量仍是估算锚点：摘要调用记录不能把 last_prompt_tokens 覆盖成摘要值。
    assert snapshot.last_prompt_tokens == turn_usage.input_tokens

    compaction_payload = compaction_events(log)[0].data
    assert compaction_payload["model"] == SELECTION.model
    assert compaction_payload["provider"] == SELECTION.provider

    assistant_events = [
        event for event in log.events if event.type is SessionEventType.ASSISTANT_MESSAGE
    ]
    assert assistant_events[-1].data["model"] == SELECTION.model
    assert assistant_events[-1].data["provider"] == SELECTION.provider
