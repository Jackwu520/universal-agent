"""P1-B `ask_user` 工具：参数校验、fail-closed 分支与答案形状。

安全口径：子代理禁用；服务缺失/不可调用 → `TOOL_BLOCKED`；无交互宿主 → `TOOL_BLOCKED`；
超时 → `TOOL_TIMEOUT`；通道异常/返回不可识别 → 报错。任何失败都**不伪造答案**。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.definitions.ask_user import (
    AskUserArgs,
    AskUserService,
    QuestionItem,
    QuestionOption,
    build_ask_user_tool,
)
from universal_agent.tool.types import ToolContext, ToolOutcome

SESSION = "s_ask_user"
OPTIONS_QUESTION: dict[str, Any] = {
    "question": "选哪个方案？",
    "header": "方案",
    "options": [
        {"label": "选项 A", "description": "更快"},
        {"label": "选项 B", "description": "更稳"},
    ],
    "multi_select": False,
}
FREE_TEXT_QUESTION: dict[str, Any] = {"question": "还有什么要补充的？"}


class _Asker:
    def __init__(
        self,
        *,
        result: Any = None,
        error: Exception | None = None,
    ) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self, session_id: str, questions: list[dict[str, Any]], timeout_s: float
    ) -> Any:
        self.calls.append(
            {"session_id": session_id, "questions": questions, "timeout_s": timeout_s}
        )
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        return {"answered": True, "timed_out": False, "answers": ["选项 A"]}


def _ctx(services: dict[str, object]) -> ToolContext:
    return ToolContext(session_id=SESSION, turn=1, step=1, services=services)


async def _call(services: dict[str, object], payload: dict[str, Any]) -> ToolOutcome:
    handler = build_ask_user_tool().handler
    return await handler(_ctx(services), AskUserArgs.model_validate(payload))


def test_ask_user_definition_contract() -> None:
    definition = build_ask_user_tool()
    assert definition.name == "ask_user"
    assert definition.category == "planning"
    assert definition.priority == 7
    assert definition.danger is DangerLevel.READ
    assert definition.always_visible is False
    assert definition.concurrency_safe is False
    assert definition.timeout_s == 1900.0
    assert definition.danger_when is None
    assert definition.args_model is AskUserArgs
    # 选项模型与协议契约可运行时校验。
    assert QuestionOption(label="A").description == ""
    assert QuestionItem(question="q").options is None
    assert isinstance(_Asker(), AskUserService)


def test_ask_user_args_accepts_options_and_free_text() -> None:
    args = AskUserArgs.model_validate(
        {"questions": [OPTIONS_QUESTION, FREE_TEXT_QUESTION], "timeout_s": 45}
    )
    assert len(args.questions) == 2
    assert args.timeout_s == 45
    assert args.questions[0].header == "方案"
    assert [option.label for option in args.questions[0].options or []] == ["选项 A", "选项 B"]
    assert args.questions[1].options is None
    minimal = AskUserArgs.model_validate({"questions": [{"question": "在吗？"}]})
    assert minimal.timeout_s == 300
    multi = AskUserArgs.model_validate(
        {
            "questions": [
                {
                    "question": "选哪些？",
                    "options": [{"label": "A"}, {"label": "B"}],
                    "multi_select": True,
                }
            ]
        }
    )
    assert multi.questions[0].multi_select is True


@pytest.mark.parametrize(
    ("payload", "needle"),
    [
        ({"questions": []}, None),
        ({"questions": [{"question": "q"}] * 9}, None),
        ({"questions": [{"question": ""}]}, None),
        (
            {"questions": [{"question": "q", "options": [{"label": "只有一项"}]}]},
            "2–4 个选项",
        ),
        (
            {
                "questions": [
                    {
                        "question": "q",
                        "options": [{"label": f"选项{i}"} for i in range(5)],
                    }
                ]
            },
            "2–4 个选项",
        ),
        ({"questions": [{"question": "q", "options": []}]}, "2–4 个选项"),
        ({"questions": [{"question": "q", "multi_select": True}]}, "必须提供 options"),
        (
            {
                "questions": [
                    {
                        "question": "q",
                        "options": [{"label": "A"}, {"label": "B"}],
                        "multi_select": True,
                    },
                    {"question": "q2", "options": None, "multi_select": True},
                ]
            },
            "必须提供 options",
        ),
        ({"questions": [{"question": "q"}], "timeout_s": 9}, None),
        ({"questions": [{"question": "q"}], "timeout_s": 1801}, None),
        ({"questions": [{"question": "q"}], "timeout_s": 0}, None),
        ({"questions": [{"question": "q", "options": [{"label": ""}, {"label": "B"}]}]}, None),
    ],
)
def test_ask_user_args_rejects_invalid_payloads(
    payload: dict[str, Any], needle: str | None
) -> None:
    with pytest.raises(ValidationError) as caught:
        AskUserArgs.model_validate(payload)
    if needle is not None:
        assert needle in str(caught.value)


def test_ask_user_args_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        AskUserArgs.model_validate({"questions": [{"question": "q"}], "fake_answer": "x"})
    with pytest.raises(ValidationError):
        AskUserArgs.model_validate({"questions": [{"question": "q", "answer": "x"}]})


async def test_ask_user_subagent_is_blocked() -> None:
    asker = _Asker()
    outcome = await _call(
        {"ask_user": asker, "is_subagent": True},
        {"questions": [OPTIONS_QUESTION]},
    )
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_BLOCKED)
    assert "子代理" in outcome.content
    assert asker.calls == []


async def test_ask_user_missing_or_non_callable_service_is_blocked() -> None:
    missing = await _call({}, {"questions": [OPTIONS_QUESTION]})
    assert missing.is_error
    assert missing.code == str(ErrorCode.TOOL_BLOCKED)
    assert "没有装配" in missing.content
    wrong = await _call({"ask_user": "not-callable"}, {"questions": [OPTIONS_QUESTION]})
    assert wrong.is_error
    assert wrong.code == str(ErrorCode.TOOL_BLOCKED)


async def test_ask_user_answered_returns_json_answers() -> None:
    asker = _Asker(result={"answered": True, "timed_out": False, "answers": ["选项 A", "补充说明"]})
    outcome = await _call(
        {"ask_user": asker},
        {"questions": [OPTIONS_QUESTION, FREE_TEXT_QUESTION], "timeout_s": 60},
    )
    assert not outcome.is_error
    assert outcome.code is None
    assert outcome.value == {"answers": ["选项 A", "补充说明"]}
    assert json.loads(outcome.content) == {"answers": ["选项 A", "补充说明"]}


async def test_ask_user_passes_payload_and_timeout_to_service() -> None:
    asker = _Asker()
    await _call(
        {"ask_user": asker},
        {
            "questions": [
                {**OPTIONS_QUESTION, "multi_select": True},
                FREE_TEXT_QUESTION,
            ],
            "timeout_s": 45,
        },
    )
    assert len(asker.calls) == 1
    call = asker.calls[0]
    assert call["session_id"] == SESSION
    assert call["timeout_s"] == 45.0
    assert call["questions"] == [
        {
            "question": "选哪个方案？",
            "header": "方案",
            "options": [
                {"label": "选项 A", "description": "更快"},
                {"label": "选项 B", "description": "更稳"},
            ],
            "multi_select": True,
        },
        {
            "question": "还有什么要补充的？",
            "header": "",
            "options": [],
            "multi_select": False,
        },
    ]


async def test_ask_user_timed_out_is_timeout_error_without_answers() -> None:
    asker = _Asker(result={"answered": False, "timed_out": True, "answers": []})
    outcome = await _call({"ask_user": asker}, {"questions": [OPTIONS_QUESTION]})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_TIMEOUT)
    assert "未在时限内" in outcome.content
    assert "不要臆造答案" in outcome.content
    assert outcome.value is None


async def test_ask_user_no_host_is_blocked() -> None:
    asker = _Asker(result={"answered": False, "timed_out": False, "error": "no_host"})
    outcome = await _call({"ask_user": asker}, {"questions": [OPTIONS_QUESTION]})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_BLOCKED)
    assert "没有交互界面" in outcome.content
    assert "no_host" in outcome.content
    assert outcome.value is None


async def test_ask_user_service_exception_becomes_tool_failed() -> None:
    asker = _Asker(error=RuntimeError("channel down"))
    outcome = await _call({"ask_user": asker}, {"questions": [OPTIONS_QUESTION]})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "等待用户回答失败" in outcome.content
    assert "channel down" in outcome.content
    assert outcome.value is None


@pytest.mark.parametrize(
    ("result", "code"),
    [
        ("not-a-dict", ErrorCode.TOOL_FAILED),
        ({"answered": True, "timed_out": False, "answers": "not-a-list"}, ErrorCode.TOOL_FAILED),
        ({"answered": True, "timed_out": False}, ErrorCode.TOOL_FAILED),
        ({"answered": False, "timed_out": False}, ErrorCode.TOOL_TIMEOUT),
    ],
)
async def test_ask_user_unrecognized_results_fail_closed(result: Any, code: ErrorCode) -> None:
    asker = _Asker(result=result)
    outcome = await _call({"ask_user": asker}, {"questions": [OPTIONS_QUESTION]})
    assert outcome.is_error
    assert outcome.code == str(code)
    assert outcome.value is None
