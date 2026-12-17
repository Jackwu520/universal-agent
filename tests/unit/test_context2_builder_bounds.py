"""Context 2.0 上下文硬上限与截断提示。"""

from __future__ import annotations

from universal_agent.agent.context.builder.builder import (
    ContextBuilder,
    estimate_chars,
)
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    Message,
    SystemMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
)


def _nodes(long_text: str) -> list[tuple[int, Message]]:
    return [
        (0, SystemMessage(content=[TextBlock(text="sys")])),
        (1, UserMessage(content=[TextBlock(text="把结果整理成摘要")])),
        (
            2,
            AssistantMessage(
                content=[
                    TextBlock(text="读取大文件"),
                    ToolCallBlock(id="c1", name="read_file", arguments={"path": "a.txt"}),
                ]
            ),
        ),
        (3, ToolResultMessage(tool_call_id="c1", content=[TextBlock(text=long_text)])),
    ]


def test_builder_truncates_long_tool_result_within_hard_cap() -> None:
    built = ContextBuilder(max_chars=400, min_units=1).build(_nodes("中段内容-" * 400))

    assert built.truncated
    assert 3 in built.truncated_seqs
    total = sum(estimate_chars([message]) for message in built.messages)
    assert total <= 400, "max_chars 是硬上限：当前任务组自身超预算时也要压进预算"
    tool_text = next(m.text for m in built.messages if m.role == "tool")
    assert "中间已截断" in tool_text
    # 未开启任务回查时不得向模型推荐不存在的 task_recall 工具。
    assert "task_recall" not in tool_text
    assert "seq:3" in tool_text


def test_builder_hint_mentions_task_recall_only_when_enabled() -> None:
    built = ContextBuilder(max_chars=400, min_units=1, recall_hint=True).build(
        _nodes("中段内容-" * 400)
    )

    tool_text = next(m.text for m in built.messages if m.role == "tool")
    assert "task_recall" in tool_text and "seq:3" in tool_text
