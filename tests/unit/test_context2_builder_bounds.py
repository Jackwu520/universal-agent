"""Context 2.0 上下文硬上限与截断提示。"""

from __future__ import annotations

from universal_agent.context.builder import (
    ContextBuilder,
    estimate_chars,
)
from universal_agent.model.types import (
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


def test_runtime_snapshot_is_counted_before_history_is_truncated() -> None:
    nodes = _nodes("中段内容-" * 400)
    snapshot = UserMessage(content=[TextBlock(text="本步状态" * 32)])
    built = ContextBuilder(max_chars=500).build(nodes, runtime_snapshot=snapshot)

    assert built.messages[1] == snapshot
    assert built.messages[2] == nodes[1][1]
    assert estimate_chars(built.messages) <= 500


def test_builder_keeps_current_task_message_intact_until_other_text_exhausted() -> None:
    task_text = (
        "请阅读当前工作区的 SPEC.md，并在当前工作区实现 ledgerkit 项目：按规格创建所有模块、"
        "tests 目录下的 unittest 测试和 README.md。不要使用第三方依赖，不要修改 SPEC.md。"
    )
    nodes: list[tuple[int, Message]] = [
        (0, SystemMessage(content=[TextBlock(text="sys")])),
        (1, UserMessage(content=[TextBlock(text=task_text)])),
        (
            2,
            AssistantMessage(
                content=[
                    TextBlock(text="读取大文件"),
                    ToolCallBlock(id="c1", name="read_file", arguments={"path": "a.txt"}),
                ]
            ),
        ),
        (3, ToolResultMessage(tool_call_id="c1", content=[TextBlock(text="文件内容-" * 400)])),
    ]
    built = ContextBuilder(max_chars=420, min_units=1).build(nodes)

    total = sum(estimate_chars([message]) for message in built.messages)
    assert total <= 420
    user_text = next(m.text for m in built.messages if m.role == "user")
    assert user_text == task_text, "当前任务指令不能先于工具结果被截断"
    tool_text = next(m.text for m in built.messages if m.role == "tool")
    assert "中间已截断" in tool_text


def test_builder_still_enforces_hard_cap_for_oversized_current_task_alone() -> None:
    huge_task = "任务要求：" + "必须遵守的约束。" * 200
    nodes = [
        (0, SystemMessage(content=[TextBlock(text="sys")])),
        (1, UserMessage(content=[TextBlock(text=huge_task)])),
    ]
    built = ContextBuilder(max_chars=300, min_units=1).build(nodes)

    total = sum(estimate_chars([message]) for message in built.messages)
    assert total <= 300
    user_text = next(m.text for m in built.messages if m.role == "user")
    assert "中间已截断" in user_text
