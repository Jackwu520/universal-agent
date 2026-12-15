"""上下文裁剪、任务、指标。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fakes.fake_llm import text_stream, tool_stream
from universal_agent.agent.context.builder.builder import (
    IMAGE_CHARS,
    KEEP_IMAGES,
    ContextBuilder,
    count_images,
    estimate_chars,
    group_units,
)
from universal_agent.agent.context.session.events import SessionEvent, SessionEventType
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    FinishReason,
    ImageBlock,
    Message,
    SystemMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.exceptions.errors import LlmError
from universal_agent.agent.kernel.types.cancel import CancelCause, CancelToken
from universal_agent.agent.runtime.task.jobs import EVENT_JOB_FINISHED, JobManager, JobState
from universal_agent.platform.infrastructure.observability.metrics import SessionMetrics


def _user(text: str) -> UserMessage:
    return UserMessage(content=[TextBlock(text=text)])


def _assistant(text: str, call_id: str | None = None) -> AssistantMessage:
    if call_id:
        return AssistantMessage(
            content=[TextBlock(text=text), ToolCallBlock(id=call_id, name="t", arguments={})]
        )
    return AssistantMessage(content=[TextBlock(text=text)])


def _tool_result(call_id: str) -> ToolResultMessage:
    return ToolResultMessage(tool_call_id=call_id, content=[TextBlock(text="r")])


def _sys() -> SystemMessage:
    return SystemMessage(content=[TextBlock(text="sys")])


def _nodes(messages: list[Message], *, system: bool = True) -> list[tuple[int, Message]]:
    """把消息列表包成 `ContextBuilder.build` 要的节点。

    seq 是**日志里的身份**，裁剪要靠它把"遮掉哪一段"报回会话日志。这里用序号
    顶替：这些用例只关心"裁不裁、裁得对不对"，不关心真实 seq。
    """
    head: list[Message] = [_sys()] if system else []
    return [(index, message) for index, message in enumerate(head + list(messages))]


def test_group_units_keeps_tool_pairs_together() -> None:
    units = group_units([_user("a"), _assistant("b", "c1"), _tool_result("c1"), _assistant("c")])
    assert [len(unit) for unit in units] == [1, 2, 1]


def test_context_trimming_never_splits_tool_pairs() -> None:
    messages: list[Message] = []
    for index in range(6):
        messages.append(_user(f"任务 {index} " + "x" * 200))
        messages.append(_assistant("调用工具", f"c{index}"))
        messages.append(_tool_result(f"c{index}"))
    messages.append(_user("最后一条"))

    builder = ContextBuilder(max_chars=700, min_units=1)
    built = builder.build(_nodes(messages))

    assert built.messages[0].role == "system"
    assert built.trimmed and built.dropped_units > 0
    assert "已省略" not in built.messages[0].text, "裁剪不许改 system——那是绕过日志改历史"
    # 最后一个 tool 消息前必然是它的 assistant call，否则 provider 会 400。
    for position, message in enumerate(built.messages):
        if isinstance(message, ToolResultMessage):
            assert isinstance(built.messages[position - 1], AssistantMessage)
    assert isinstance(built.messages[-1], UserMessage) and built.messages[-1].text == "最后一条"


def test_trimming_refuses_to_drop_the_only_task() -> None:
    """只剩任务一组可裁时，宁可超预算也不裁。

    这条以前是文档里的硬规则（"不能丢掉最后一条 user 消息"），代码却没实现：
    循环条件只有 `min_units`，而它数的是"还剩几组"。构造"任务 + 一串工具往返"，
    预算压到只剩两组时，留下的是最后两轮工具往返，任务消息已经没了——请求变成
    "system + assistant(tool_calls) + tool_result"，模型没有任务可做，日志里却一切正常。

    超预算的请求会被上游 400，进而触发强制压缩——那是**响亮**的失败；
    发一个没有任务的请求是**静默**的失败。两害相权，取前者。
    """
    messages: list[Message] = [_user("把配置改成新端口")]
    for index in range(6):
        messages.append(_assistant("调用工具", f"c{index}"))
        messages.append(_tool_result(f"c{index}"))

    built = ContextBuilder(max_chars=200, min_units=2).build(_nodes(messages))

    assert built.dropped_units == 0, "唯一能裁的就是任务本身，所以一组都不能裁"
    assert any("把配置改成新端口" in message.text for message in built.messages)


def test_trimming_stops_before_the_current_task() -> None:
    """任务不在队首时，它前面的旧历史照常裁，任务本身必须留。"""
    messages: list[Message] = [_user("旧任务")]
    for index in range(6):
        messages.append(_assistant("调用工具", f"c{index}"))
        messages.append(_tool_result(f"c{index}"))
    messages.append(_user("现在的任务"))
    for index in range(6, 9):
        messages.append(_assistant("调用工具", f"c{index}"))
        messages.append(_tool_result(f"c{index}"))

    built = ContextBuilder(max_chars=450, min_units=1).build(_nodes(messages))

    texts = [message.text for message in built.messages]
    assert built.trimmed and built.dropped_units > 0
    assert "现在的任务" in texts
    assert all("旧任务" not in text for text in texts)


def test_trimming_reports_which_seqs_it_dropped() -> None:
    """裁剪必须交得出被丢掉的 seq 区间，否则会话日志没法写 `context/trimmed`。"""
    messages: list[Message] = [_user(f"第 {i} 句 " + "y" * 300) for i in range(8)]
    built = ContextBuilder(max_chars=600, min_units=1).build(_nodes(messages))

    assert built.trimmed
    assert built.dropped_seqs, "被丢的节点必须能指名道姓"
    # 区间必须从最早的节点开始、且连续——中间断开就意味着漏掉了某条消息的遮蔽记录。
    assert built.dropped_seqs == tuple(range(1, 1 + len(built.dropped_seqs)))
    assert built.dropped_chars > 0


def test_estimate_chars_counts_tool_arguments() -> None:
    plain = estimate_chars([_assistant("x")])
    with_call = estimate_chars([_assistant("x", "c1")])
    assert with_call > plain


# ——— 图片：按张数收窄，再按字符预算裁剪 ———
#
# 手机世界每次观察都带图之后，图是会话里长得最快的东西。两条规则：
# 图片在预算里有分量（否则预算对它毫无察觉）；请求里只留最近 KEEP_IMAGES 张，
# 更早的换成一句占位——而且只能换在**副本**上，日志里的消息不动。


def _observed(call_id: str, picture: str | None = "file:///E:/shots/view.jpg") -> ToolResultMessage:
    """一次带截图的观察：文字 + 图。`picture=None` 是同一条观察不带图的版本。"""
    return ToolResultMessage(
        tool_call_id=call_id,
        content=[
            TextBlock(text="前台：桌面"),
            *([ImageBlock(media_type="image/jpeg", url=picture)] if picture else []),
        ],
    )


def _looks(count: int, *, picture: str | None = "file:///E:/shots/view.jpg") -> list[Message]:
    """`count` 次"调用 → 带图的观察结果"。`picture=None` 是不带图的同一串消息。"""
    surface: list[Message] = []
    for index in range(count):
        surface += [_assistant("看一下", f"c{index}"), _observed(f"c{index}", picture)]
    return surface


def test_estimate_chars_counts_pictures() -> None:
    """图片记 0 字符等于告诉预算"图片不要钱"。"""
    plain = estimate_chars([_observed("c1", None)])
    with_picture = estimate_chars([_observed("c1")])
    assert with_picture - plain == IMAGE_CHARS


def test_context_keeps_only_the_latest_two_pictures() -> None:
    built = ContextBuilder().build(_nodes(_looks(4)))

    results = [message for message in built.messages if isinstance(message, ToolResultMessage)]
    assert [len(result.images) for result in results] == [0, 0, 1, 1]
    assert "前台：桌面" in results[0].text, "文字照常保留"
    assert "更早的截图已省略" in results[0].text
    assert "更早的截图已省略" not in results[2].text


def test_thinning_pictures_never_touches_the_logged_messages() -> None:
    """surface 里的消息就是会话日志里的对象：裁剪只能产出副本，改它等于篡改历史。"""
    logged = _looks(3)

    ContextBuilder().build(_nodes(logged))

    assert [
        len(message.images) for message in logged if isinstance(message, ToolResultMessage)
    ] == [
        1,
        1,
        1,
    ]


def test_thinned_pictures_do_not_reserve_budget() -> None:
    """先收窄图片再算预算：被占位替换的图不能再占字符，否则会多裁掉几组本来放得下的消息。"""
    # 预算刚好放得下"全部文字 + 保留的那两张图 + 四句占位"。图要是还按原样计入，
    # 会多出四张图的分量，最老的几组就会被裁掉。
    text_only = sum(estimate_chars([message]) for message in _looks(6, picture=None))
    builder = ContextBuilder(
        max_chars=estimate_chars([_sys()]) + text_only + KEEP_IMAGES * IMAGE_CHARS + 200
    )

    built = builder.build(_nodes(_looks(6)))

    assert not built.trimmed, "被占位替换的图不能再占预算"
    assert len([m for m in built.messages if isinstance(m, ToolResultMessage)]) == 6


def test_one_result_with_three_pictures_keeps_the_last_two() -> None:
    message = ToolResultMessage(
        tool_call_id="c1",
        content=[
            TextBlock(text="三张图"),
            *[
                ImageBlock(media_type="image/jpeg", url=f"file:///E:/shots/{name}.jpg")
                for name in "abc"
            ],
        ],
    )

    built = ContextBuilder().build(_nodes([_assistant("看", "c1"), message]))

    result = built.messages[-1]
    assert [type(block).__name__ for block in result.content] == [
        "TextBlock",
        "TextBlock",
        "ImageBlock",
        "ImageBlock",
    ]
    assert result.images[0].url == "file:///E:/shots/b.jpg"
    assert len(message.images) == 3, "原消息不动"


def test_a_picture_sent_by_the_user_counts_toward_the_same_limit() -> None:
    """额度是"一次请求留几张图"，不区分图是谁附的。"""
    mine = UserMessage(
        content=[
            TextBlock(text="这是不是刚才那个界面"),
            ImageBlock(media_type="image/png", url="file:///E:/shots/mine.png"),
        ]
    )
    surface: list[Message] = [*_looks(2), mine]

    built = ContextBuilder().build(_nodes(surface))

    results = [message for message in built.messages if isinstance(message, ToolResultMessage)]
    assert [len(result.images) for result in results] == [0, 1]
    assert isinstance(built.messages[-1], UserMessage) and count_images(built.messages[-1]) == 1


async def test_jobs_success_failure_cancel() -> None:
    bus = TypedEventBus()
    finished: list[str] = []

    async def record(payload: object) -> None:
        finished.append(type(payload).__name__)

    bus.on(EVENT_JOB_FINISHED, record)
    manager = JobManager(bus=bus)

    async def ok(token: CancelToken) -> str:
        await asyncio.sleep(0)
        return "done"

    async def boom(token: CancelToken) -> str:
        raise LlmError("nope")

    async def forever(token: CancelToken) -> str:
        await token.wait()
        return "stopped"

    job = manager.submit("ok", ok)
    assert (await manager.wait(job.id)).state is JobState.SUCCEEDED

    failed = manager.submit("boom", boom)
    assert (await manager.wait(failed.id)).state is JobState.FAILED

    hanging = manager.submit("hang", forever)
    await asyncio.sleep(0.02)
    assert manager.cancel(hanging.id, CancelCause.USER) is True
    assert (await manager.wait(hanging.id)).state is JobState.CANCELLED
    assert manager.cancel("nope") is False
    assert len(finished) == 3
    await manager.shutdown()


def test_metrics_from_events() -> None:
    events = [
        SessionEvent(
            seq=0, ts="2026-12-03T00:00:00Z", type=SessionEventType.TURN_START, data={"turn": 1}
        ),
        SessionEvent(
            seq=1,
            ts="2026-12-03T00:00:01Z",
            type=SessionEventType.STEP_START,
            data={"turn": 1, "step": 1},
        ),
        SessionEvent(
            seq=2,
            ts="2026-12-03T00:00:02Z",
            type=SessionEventType.ASSISTANT_MESSAGE,
            data={
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "hi"}],
                    "finish": "tool_calls",
                },
                "usage": {"input_tokens": 10, "output_tokens": 3},
            },
        ),
        SessionEvent(
            seq=3,
            ts="2026-12-03T00:00:03Z",
            type=SessionEventType.TOOL_CALL,
            data={"tool_call_id": "c1", "name": "x", "turn": 1, "step": 1},
        ),
        SessionEvent(
            seq=4,
            ts="2026-12-03T00:00:04Z",
            type=SessionEventType.TOOL_RESULT,
            data={
                "message": {
                    "role": "tool",
                    "tool_call_id": "c1",
                    "content": [{"type": "text", "text": "err"}],
                },
                "code": "TOOL_FAILED",
            },
        ),
        SessionEvent(
            seq=5,
            ts="2026-12-03T00:00:05Z",
            type=SessionEventType.LLM_RETRY,
            data={"attempt": 1, "delay": 0.1, "code": "X", "message": "m", "turn": 1, "step": 1},
        ),
        SessionEvent(
            seq=6,
            ts="2026-12-03T00:00:06Z",
            type=SessionEventType.TURN_END,
            data={"turn": 1, "reason": "aborted"},
        ),
    ]
    metrics = SessionMetrics.from_events(events)
    assert metrics.turns_started == 1
    assert metrics.turns_aborted == 1
    assert metrics.tool_calls == 1
    assert metrics.tool_errors == 1
    assert metrics.retries == 1
    assert metrics.usage.input_tokens == 10


async def test_turn_result_reports_max_tokens(tmp_path: Path) -> None:
    from fakes.loop_harness import Harness  # 复用 loop 测试的装配
    from universal_agent.agent.context.session.events import TurnEndReason
    from universal_agent.security.policy.permission import PermissionMode

    harness = Harness(
        tmp_path,
        [text_stream("cut off", finish=FinishReason.MAX_TOKENS)],
        mode=PermissionMode.ALLOW,
    )
    agent, _, log = await harness.build()
    agent.send("长文")
    result = await agent.run_turn()
    assert result is not None
    assert result.reason is TurnEndReason.MAX_TOKENS
    assert result.interrupted is True
    assert log.events[-1].data["reason"] == TurnEndReason.MAX_TOKENS


async def test_tool_stream_then_text_is_two_steps(tmp_path: Path) -> None:
    from fakes.loop_harness import Harness
    from universal_agent.security.policy.permission import PermissionMode

    harness = Harness(
        tmp_path,
        [
            tool_stream([("c1", "echo", {"text": "a"})]),
            text_stream("done", usage=Usage(output_tokens=5)),
        ],
        mode=PermissionMode.ALLOW,
    )
    agent, _, log = await harness.build()
    agent.send("go")
    result = await agent.run_turn()
    assert result is not None
    assert result.steps == 2
    assert result.usage.output_tokens == 5
    assert SessionEventType.STEP_END in [e.type for e in log.events]
