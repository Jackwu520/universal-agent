"""D01：assistant 的 tool_calls.arguments 不能从上下文分类里漏掉。

一条写入长文件的调用参数可达数千字符；过去 classify_context 只统计 content 的
text part，面板会把这块历史输入算成 0。测试必须用**真实 wire format**
（to_openai_messages 生成），否则虚构格式会让缺陷"测试全绿却真实无效"。
"""

from __future__ import annotations

from typing import Any

from universal_agent.model.openai_compat import to_openai_messages
from universal_agent.model.types import AssistantMessage, ToolCallBlock, user_text
from universal_agent.observability.llm_trace import classify_context


def _payload(messages: list[Any]) -> dict[str, Any]:
    """用真实适配器生成 wire payload，不手写虚构格式。"""
    return {"model": "test-model", "messages": to_openai_messages(messages), "stream": True}


def test_tool_call_arguments_counted_separately() -> None:
    blob = "x" * 2000
    payload = _payload(
        [
            user_text("写一个文件"),
            AssistantMessage(
                content=[
                    ToolCallBlock(
                        id="c1", name="write_file", arguments={"path": "a.py", "content": blob}
                    ),
                ]
            ),
        ]
    )
    rows = {row["category"]: row for row in classify_context(payload, ())}
    # 真实 payload：tool_calls 在顶层，arguments 是 JSON 字符串（含引号与转义）
    assert rows["tool_arguments"]["chars"] >= 2000
    assert rows["tool_results"]["chars"] == 0  # 无 tool 消息
    assert rows["history_summary"]["chars"] == 0  # content 为 None


def test_tool_arguments_separate_from_tool_results() -> None:
    wire = to_openai_messages(
        [
            AssistantMessage(
                content=[
                    ToolCallBlock(id="c1", name="write_file", arguments={"content": "y" * 1000}),
                ]
            ),
        ]
    )
    payload = {
        "model": "m",
        "messages": [*wire, {"role": "tool", "tool_call_id": "c1", "content": "wrote 10 bytes"}],
    }
    rows = {row["category"]: row for row in classify_context(payload, ())}
    assert rows["tool_arguments"]["chars"] >= 1000
    assert rows["tool_results"]["chars"] < 100


def test_no_tool_call_keeps_arguments_zero() -> None:
    payload = _payload([user_text("hi"), AssistantMessage(content=[])])
    rows = {row["category"]: row for row in classify_context(payload, ())}
    assert rows["tool_arguments"]["chars"] == 0


def test_content_embedded_tool_call_compat() -> None:
    """兼容形态：content 数组内嵌 type=tool_call（自定义适配器/旧导出）也要计入。"""
    payload = {
        "model": "m",
        "messages": [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "调用工具"},
                    {"type": "tool_call", "id": "c1", "arguments": {"blob": "z" * 500}},
                ],
            }
        ],
    }
    rows = {row["category"]: row for row in classify_context(payload, ())}
    assert rows["tool_arguments"]["chars"] >= 500


def test_multiple_tool_calls_accumulate() -> None:
    payload = _payload(
        [
            AssistantMessage(
                content=[
                    ToolCallBlock(id="c1", name="a", arguments={"x": "1" * 100}),
                    ToolCallBlock(id="c2", name="b", arguments={"y": "2" * 150}),
                ]
            ),
        ]
    )
    rows = {row["category"]: row for row in classify_context(payload, ())}
    assert rows["tool_arguments"]["chars"] >= 250
