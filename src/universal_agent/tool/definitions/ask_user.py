"""`ask_user`：向用户提出结构化问题并等待回答（P1-B）。

为什么不是让模型在回复里问一句就结束：一轮 turn 结束后模型不会再等用户，
"问一句"与"拿到答案继续做"是两件事。`ask_user` 在执行器 handler 里 await 一个
进程内等待表（`bootstrap/question_wiring.py::QuestionBroker`，由装配层经
`ctx.services["ask_user"]` 注入），前端轮询待答问题并提交答案后唤醒它。

安全口径：**fail-closed，绝不伪造答案**。
- 子代理禁用（没有可信的用户入口，也避免子代理挂在等答）；
- 没有交互宿主（CLI / 测试未装配 `question_host`）→ `TOOL_BLOCKED`；
- 超时未答 → `TOOL_TIMEOUT`，文案明确提醒不要臆造答案；
- 没有 service / 返回不可识别 → 报错而不是当作已回答。

本模块只依赖 tool/kernel/security 与 pydantic：不 import 运行时与 API 层。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

_SUBAGENT_BLOCKED = "子代理不能直接向用户提问，请在最终结论中写明需要确认的问题"
_NO_HOST_BLOCKED = "当前运行没有交互界面，无法向用户提问（不要臆造答案）"
_TIMED_OUT = "用户未在时限内回答，问题未得到答复（不要臆造答案）"


@runtime_checkable
class AskUserService(Protocol):
    """问答通道：装配层注入 `async (session_id, questions, timeout_s) -> result`。"""

    def __call__(
        self, session_id: str, questions: list[dict[str, Any]], timeout_s: float
    ) -> Awaitable[dict[str, Any]]: ...


class QuestionOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=80, description="选项文本（用户可点选）")
    description: str = Field(default="", max_length=200, description="选项补充说明（可选）")


class QuestionItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=500, description="要问用户的问题")
    header: str = Field(default="", max_length=20, description="短标题（可选）")
    options: list[QuestionOption] | None = Field(
        default=None,
        description="2–4 个选项；不填则自由文本回答",
    )
    multi_select: bool = Field(
        default=False, description="选项是否可多选（仅当提供 options 时可用）"
    )

    @model_validator(mode="after")
    def _check_options(self) -> QuestionItem:
        if self.options is not None and not (2 <= len(self.options) <= 4):
            raise ValueError("options 若提供必须为 2–4 个选项（不提供则自由文本回答）")
        if self.multi_select and not self.options:
            raise ValueError("multi_select=true 时必须提供 options（2–4 个选项）")
        return self


class AskUserArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    questions: list[QuestionItem] = Field(
        min_length=1, max_length=8, description="要问用户的问题列表（1–8 个）"
    )
    timeout_s: int = Field(
        default=300,
        ge=10,
        le=1800,
        description="等待用户回答的超时秒数（10–1800，默认 300）",
    )


def _blocked(content: str) -> ToolOutcome:
    return ToolOutcome(content=content, is_error=True, code=str(ErrorCode.TOOL_BLOCKED))


async def _ask_user(ctx: ToolContext, args: AskUserArgs) -> ToolOutcome:
    if ctx.services.get("is_subagent"):
        return _blocked(_SUBAGENT_BLOCKED)
    asker = ctx.services.get("ask_user")
    if not isinstance(asker, AskUserService):
        return _blocked("问答通道没有装配，无法向用户提问（不要臆造答案）")
    payload: list[dict[str, Any]] = [
        {
            "question": item.question,
            "header": item.header,
            "options": [
                {"label": option.label, "description": option.description}
                for option in (item.options or [])
            ],
            "multi_select": item.multi_select,
        }
        for item in args.questions
    ]
    try:
        result: Any = await asker(ctx.session_id, payload, float(args.timeout_s))
    except Exception as exc:  # 通道异常按失败处理：不冒充用户回答
        return ToolOutcome(
            content=f"等待用户回答失败：{type(exc).__name__}: {exc}（不要臆造答案）",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    if not isinstance(result, dict):
        return ToolOutcome(
            content="问答通道返回了无法识别的结果（不要臆造答案）",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    if result.get("answered") is True:
        raw_answers = result.get("answers")
        if not isinstance(raw_answers, list):
            return ToolOutcome(
                content="问答通道没有返回有效答案（不要臆造答案）",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        answers: list[JsonValue] = [str(item) for item in raw_answers]
        return ToolOutcome(
            content=json.dumps({"answers": answers}, ensure_ascii=False),
            value={"answers": answers},
        )
    if result.get("timed_out"):
        return ToolOutcome(
            content=_TIMED_OUT,
            is_error=True,
            code=str(ErrorCode.TOOL_TIMEOUT),
        )
    error = result.get("error")
    if error:
        return _blocked(f"{_NO_HOST_BLOCKED}（{error}）")
    return ToolOutcome(
        content="用户未给出答案（不要臆造答案）",
        is_error=True,
        code=str(ErrorCode.TOOL_TIMEOUT),
    )


def build_ask_user_tool() -> ToolDefinition:
    return ToolDefinition(
        name="ask_user",
        priority=7,
        category="planning",
        always_visible=False,
        description=(
            "向用户提出 1–8 个结构化问题并等待回答；适合需求澄清、方案选择与需要用户拍板的取舍。"
            "每题可带 2–4 个选项（用户点选；multi_select=true 可多选），不填 options 则由用户"
            "自由文本回答；timeout_s 默认 300（10–1800）。超时未答或没有交互界面会返回错误"
            "（不要臆造答案）。仅主会话可用（子代理禁用）。"
        ),
        args_model=AskUserArgs,
        handler=_ask_user,
        danger=DangerLevel.READ,
        concurrency_safe=False,
        timeout_s=1900.0,
    )


__all__ = [
    "AskUserArgs",
    "AskUserService",
    "QuestionItem",
    "QuestionOption",
    "build_ask_user_tool",
]
