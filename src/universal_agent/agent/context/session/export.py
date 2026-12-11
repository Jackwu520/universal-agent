"""会话导出：markdown 给人读，json 用于归档。

从 CLI 里抽出来，是因为渲染逻辑要能被测试，而 typer 命令不宜承载纯函数。
导出只消费事件流，不碰运行时状态——会话关闭后仍可离线重放，这是 JSONL 唯一事实的直接收益。
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from universal_agent.agent.context.session.events import SessionEvent, SessionEventType
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.intelligence.contracts.types import JsonValue, ToolResultMessage
from universal_agent.platform.infrastructure.observability.metrics import SessionMetrics
from universal_agent.platform.infrastructure.observability.summary import (
    failure_reason,
    tool_summary,
)


def render_markdown(log: SessionLog) -> str:
    events = log.events
    metrics = SessionMetrics.from_events(events)
    calls = _calls_by_id(events)

    head = [f"# {log.meta.title or log.session_id}", "", f"- session: `{log.session_id}`"]
    head.append(f"- 创建: {log.meta.created:%Y-%m-%d %H:%M}")
    if model := _last_model(events):
        head.append(f"- 模型: {model}")
    if metrics.usage.total():
        head.append(
            f"- 用量: {metrics.usage.input_tokens} 输入 / {metrics.usage.output_tokens} 输出 tokens"
        )
    head.append(
        f"- 统计: {metrics.turns_started} 轮 / {metrics.steps} 步 / "
        f"{metrics.tool_calls} 次工具调用"
        + (f"（{metrics.tool_errors} 次失败）" if metrics.tool_errors else "")
    )

    lines = list(head)
    for event in events:
        match event.type:
            case SessionEventType.USER_MESSAGE:
                lines += ["", "## 用户", "", event.message().text.strip()]
            case SessionEventType.ASSISTANT_MESSAGE:
                text = event.message().text.strip()
                if text:
                    lines += ["", "## 助手", "", text]
            case SessionEventType.TOOL_RESULT:
                lines += ["", _tool_line(event, calls)]
    return "\n".join(lines) + "\n"


def render_json(log: SessionLog) -> str:
    return json.dumps(
        {
            "meta": log.meta.model_dump(mode="json"),
            "metrics": SessionMetrics.from_events(log.events).model_dump(mode="json"),
            "events": [e.model_dump(mode="json", exclude_none=True) for e in log.events],
        },
        ensure_ascii=False,
        indent=2,
    )


def _tool_line(event: SessionEvent, calls: dict[str, tuple[str, dict[str, JsonValue]]]) -> str:
    """一行工具结果。成功展示"做了什么"，失败展示"为什么不行"。"""
    name, arguments = calls.get(_call_id(event), ("tool", {}))
    content = event.message().text
    failed = event.tool_result_code() is not None

    if failed:
        detail = failure_reason(content)
        mark = "✗"
    else:
        detail = tool_summary(name, arguments, event.tool_result_value(), content)
        mark = "✓"

    duration = event.data.get("duration_ms")
    suffix = f" · {duration} ms" if isinstance(duration, int) else ""
    return f"> {mark} `{name}` {detail}{suffix}"


def _call_id(event: SessionEvent) -> str:
    # tool/result 的关联 ID 在消息体内（它本就是 LLM 协议的一部分），其余事件在 data 顶层。
    if event.type is SessionEventType.TOOL_RESULT:
        message = event.message()
        return message.tool_call_id if isinstance(message, ToolResultMessage) else ""
    raw = event.data.get("tool_call_id")
    return raw if isinstance(raw, str) else ""


def _calls_by_id(
    events: Sequence[SessionEvent],
) -> dict[str, tuple[str, dict[str, JsonValue]]]:
    """tool_call_id → (工具名, 参数)。摘要需要参数补足上下文（路径、命令、模式）。"""
    mapping: dict[str, tuple[str, dict[str, JsonValue]]] = {}
    for event in events:
        if event.type is not SessionEventType.TOOL_CALL:
            continue
        name = event.data.get("name")
        arguments = event.data.get("arguments")
        call_id = _call_id(event)
        if call_id and isinstance(name, str):
            mapping[call_id] = (name, arguments if isinstance(arguments, dict) else {})
    return mapping


def _last_model(events: Sequence[SessionEvent]) -> str | None:
    model: str | None = None
    for event in events:
        if event.type is SessionEventType.ASSISTANT_MESSAGE:
            raw = event.data.get("model")
            if isinstance(raw, str):
                model = raw
    return model


__all__ = ["render_json", "render_markdown"]
