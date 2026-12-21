"""流折叠测试：协议规则是否被真正执行。"""

from __future__ import annotations

import pytest

from fakes.fake_llm import text_stream, tool_stream
from universal_agent.kernel.errors import (
    ErrorCode,
    LlmError,
)
from universal_agent.model.fold import fold_chunks
from universal_agent.model.types import (
    BlockEnd,
    BlockStart,
    FinishChunk,
    FinishReason,
    LlmErrorInfo,
    ReasoningBlock,
    ReasoningDelta,
    TextBlock,
    TextDelta,
    ToolCallBlock,
    ToolCallDelta,
    Usage,
    UsageChunk,
)

FR = FinishReason


def test_text_stream_folds_into_single_message() -> None:
    folded = fold_chunks(
        text_stream("hello world", chunk_size=3, usage=Usage(input_tokens=10, output_tokens=2))
    )

    assert folded.finish is FR.STOP
    assert folded.message.text == "hello world"
    assert folded.message.interrupted is False
    assert folded.usage == Usage(input_tokens=10, output_tokens=2)
    assert len(folded.message.content) == 1
    assert isinstance(folded.message.content[0], TextBlock)


def test_reasoning_and_text_keep_order() -> None:
    chunks = [
        BlockStart(index=0, kind="reasoning"),
        ReasoningDelta(index=0, text="thinking"),
        BlockEnd(index=0),
        BlockStart(index=1, kind="text"),
        TextDelta(index=1, text="answer"),
        BlockEnd(index=1),
        FinishChunk(reason=FR.STOP),
    ]

    folded = fold_chunks(chunks)

    assert [type(block).__name__ for block in folded.message.content] == [
        "ReasoningBlock",
        "TextBlock",
    ]
    assert isinstance(folded.message.content[0], ReasoningBlock)
    assert folded.message.content[0].text == "thinking"


def test_tool_call_arguments_are_assembled_from_deltas() -> None:
    folded = fold_chunks(tool_stream([("call_1", "read_file", {"path": "a.txt", "limit": 10})]))

    calls = folded.message.tool_calls
    assert len(calls) == 1
    assert calls[0].name == "read_file"
    assert calls[0].arguments == {"path": "a.txt", "limit": 10}
    assert calls[0].arguments_error is None
    assert folded.finish is FR.TOOL_CALLS


def test_empty_name_delta_does_not_erase_tool_name() -> None:
    """真实网关流式下发：工具名只在首个 delta 给全，后续 delta 的 name 是空串。

    空串不是 None，若判定写成 `is not None`，会把已拿到的名字冲成 ""，
    折叠出的 ToolCallBlock 跑到 Tool Runtime 就变成 TOOL_NOT_FOUND。
    """
    chunks = [
        BlockStart(index=2, kind="tool_call"),
        ToolCallDelta(index=2, id="c1", name="read_file", arguments_delta='{"path":'),
        ToolCallDelta(index=2, name="", arguments_delta=' "a.txt"}'),
        ToolCallDelta(index=2, name="", arguments_delta=""),
        BlockEnd(index=2),
        FinishChunk(reason=FR.TOOL_CALLS),
    ]

    folded = fold_chunks(chunks)

    calls = folded.message.tool_calls
    assert len(calls) == 1
    assert calls[0].name == "read_file"
    assert calls[0].arguments == {"path": "a.txt"}
    assert calls[0].arguments_error is None


def test_unclosed_tool_call_is_dropped_on_max_tokens() -> None:
    """半截 JSON 不是工具调用。丢掉它，别让 Tool Runtime 去猜。"""
    chunks = tool_stream([("call_1", "shell", {"cmd": "rm -rf /tmp/x"})], close=False)
    chunks[-1] = FinishChunk(reason=FR.MAX_TOKENS)

    folded = fold_chunks(chunks)

    assert folded.message.tool_calls == []
    assert folded.finish is FR.MAX_TOKENS


def test_invalid_tool_arguments_are_kept_with_error_flag() -> None:
    """非法 JSON 交给工具层判 INVALID_ARGUMENTS，让模型自己改，而不是整个 step 崩掉。"""
    chunks = [
        BlockStart(index=2, kind="tool_call"),
        ToolCallDelta(index=2, id="c1", name="edit_file", arguments_delta='{"path": '),
        BlockEnd(index=2),
        FinishChunk(reason=FR.TOOL_CALLS),
    ]

    folded = fold_chunks(chunks)

    call = folded.message.tool_calls[0]
    assert call.arguments == {}
    assert call.arguments_error is not None
    assert "invalid tool arguments JSON" in call.arguments_error


def test_usage_after_finish_is_protocol_violation() -> None:
    chunks = [FinishChunk(reason=FR.STOP), UsageChunk(usage=Usage(input_tokens=1))]

    with pytest.raises(LlmError) as excinfo:
        fold_chunks(chunks)

    assert excinfo.value.code is ErrorCode.LLM_BAD_RESPONSE


def test_missing_finish_marks_error_and_interrupted() -> None:
    folded = fold_chunks(text_stream("hi")[:-1])  # 去掉 finish

    assert folded.finish is FR.ERROR
    assert folded.message.interrupted is True
    assert folded.error is not None
    assert folded.error.code == str(ErrorCode.LLM_BAD_RESPONSE)


def test_error_finish_keeps_partial_text() -> None:
    chunks = text_stream("partial", finish=FinishReason.ERROR)

    folded = fold_chunks(chunks)

    assert folded.message.text == "partial"
    assert folded.message.interrupted is True
    assert folded.finish is FinishReason.ERROR


def test_block_kind_mismatch_is_rejected() -> None:
    chunks = [
        BlockStart(index=1, kind="text"),
        ReasoningDelta(index=1, text="nope"),
        FinishChunk(reason=FR.STOP),
    ]

    with pytest.raises(LlmError, match="kind mismatch"):
        fold_chunks(chunks)


def test_duplicate_block_start_is_rejected() -> None:
    chunks = [
        BlockStart(index=1, kind="text"),
        BlockStart(index=1, kind="text"),
        FinishChunk(reason=FR.STOP),
    ]

    with pytest.raises(LlmError, match="duplicate block-start"):
        fold_chunks(chunks)


def test_error_info_is_preserved() -> None:
    chunks = [
        FinishChunk(
            reason=FR.ERROR,
            error=LlmErrorInfo(code=str(ErrorCode.LLM_TIMEOUT), message="timeout"),
        )
    ]

    folded = fold_chunks(chunks)

    assert folded.error == LlmErrorInfo(code=str(ErrorCode.LLM_TIMEOUT), message="timeout")


def test_tool_call_without_name_is_dropped() -> None:
    chunks = [
        BlockStart(index=2, kind="tool_call"),
        ToolCallDelta(index=2, id="c1", arguments_delta="{}"),
        BlockEnd(index=2),
        FinishChunk(reason=FR.TOOL_CALLS),
    ]

    assert fold_chunks(chunks).message.tool_calls == []


def test_tool_call_block_type() -> None:
    folded = fold_chunks(tool_stream([("c1", "noop", {})]))
    assert isinstance(folded.message.tool_calls[0], ToolCallBlock)


# —— 网关泄漏的调用模板必须被拦下，不得当正文渲染 ——


def test_leaked_call_markup_whole_text_is_replaced_with_notice() -> None:
    """真实故障形态（2026-12-21 截图）：网关没转译工具调用，模板原文漏进 content，
    且格式漂移（`<|DSML|` 变 `< | DSML |`、参数值掉在标记外）。整条替换为说明。"""
    leaked = (
        '< | DSML | calls>< | DSML | invoke name="glob">'
        '< | DSML | parameter name="pattern" string="true">*/'
        "</ | DSML | parameter></ | DSML | invoke>"
        '< | DSML | invoke name="task_status"></ | DSML | invoke>'
        "</ | DSML | calls>"
    )

    folded = fold_chunks(text_stream(leaked))

    text = folded.message.text
    assert "DSML" not in text
    assert "glob" not in text
    assert "网关没有把它转译成可执行调用" in text


def test_leaked_call_markup_strict_format_is_also_intercepted() -> None:
    """无漂移的严格格式同样要拦，不能只认漂移形态。"""
    folded = fold_chunks(text_stream('<|DSML|invoke name="glob"><|DSML|invoke>'))

    assert folded.message.text != '<|DSML|invoke name="glob"><|DSML|invoke>'
    assert "DSML" not in folded.message.text


def test_leaked_call_markup_mixed_with_prose_only_strips_markup() -> None:
    """正文为主、混少量标记：剥标记保留正文，不整条替换。"""
    prose = (
        "报告已经写好放在 workspace 下，随后我核对了一次任务状态："
        '<|DSML|invoke name="task_status"></|DSML|invoke> 以上。'
    )

    folded = fold_chunks(text_stream(prose))

    text = folded.message.text
    assert "DSML" not in text
    assert "报告已经写好放在 workspace 下" in text
    assert "以上。" in text
    assert "网关没有把它转译成可执行调用" not in text


def test_leaked_call_markup_fullwidth_pipes_are_intercepted() -> None:
    """真实故障形态之二（2026-12-21 23:01）：竖线漂移成全角 ｜。
    那次守卫把 68 个工具 schema 全裁掉（tools_sent=0），模型没拿到任何工具定义，
    靠记忆模仿调用输出全角漂移的 DSML 模板——半角正则拦不住它。"""
    leaked = (
        '<｜DSML｜ calls>\n<｜DSML｜ invoke name="glob">\n'
        '<｜DSML｜ parameter name="pattern" string="true">*</｜DSML｜ parameter>\n'
        "</｜DSML｜ invoke>\n</｜DSML｜ calls>"
    )

    folded = fold_chunks(text_stream(leaked))

    text = folded.message.text
    assert "DSML" not in text
    assert "｜" not in text
    assert "glob" not in text
    assert "网关没有把它转译成可执行调用" in text


def test_plain_text_with_word_dsml_is_not_touched() -> None:
    """正文只是提到这个词（无标记形态）不许误伤。"""
    folded = fold_chunks(text_stream("DSML 是一种描述语言，本段没有调用标记。"))

    assert folded.message.text == "DSML 是一种描述语言，本段没有调用标记。"
