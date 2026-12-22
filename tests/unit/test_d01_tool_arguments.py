"""D01：assistant 的 tool_calls.arguments 不能从上下文分类里漏掉。

一条写入长文件的调用参数可达数千字符；过去 classify_context 只统计 text part，
面板会把这块历史输入算成 0。本测试锁定"参数单列、与工具结果分开、口径完整"。
"""

from __future__ import annotations

from typing import Any

from universal_agent.observability.llm_trace import classify_context


def _payload_with_tool_call(content: str) -> dict[str, Any]:
    return {
        "model": "test-model",
        "messages": [
            {"role": "system", "content": "规则"},
            {"role": "user", "content": "写一个文件"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "好的"},
                    {
                        "type": "tool_call",
                        "id": "c1",
                        "name": "write_file",
                        "arguments": {"path": "a.py", "content": content},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "wrote 10 bytes"},
        ],
        "stream": True,
    }


def test_tool_call_arguments_counted_separately() -> None:
    blob = "x" * 2000
    rows = {row["category"]: row for row in classify_context(_payload_with_tool_call(blob), ())}
    assert rows["tool_arguments"]["chars"] >= 2000
    # 与工具结果分开：tool_results 只含返回，不含写文件参数
    assert rows["tool_results"]["chars"] < 100
    # 历史对话只含文本部分
    assert rows["history_summary"]["chars"] < 20


def test_no_tool_call_keeps_arguments_zero() -> None:
    payload = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ],
    }
    rows = {row["category"]: row for row in classify_context(payload, ())}
    assert rows["tool_arguments"]["chars"] == 0


def test_multiple_tool_calls_accumulate() -> None:
    payload = {
        "model": "m",
        "messages": [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_call", "id": "c1", "name": "a", "arguments": {"x": "1" * 100}},
                    {"type": "tool_call", "id": "c2", "name": "b", "arguments": {"y": "2" * 150}},
                ],
            }
        ],
    }
    rows = {row["category"]: row for row in classify_context(payload, ())}
    assert rows["tool_arguments"]["chars"] >= 250
