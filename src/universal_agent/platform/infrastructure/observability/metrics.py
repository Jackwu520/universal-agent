"""从事件流派生指标。

为什么不单独埋点：**埋点会漏**。漏掉的那个计数器在出事故那天一定是关键的那个。
事件流已经是唯一事实（它决定了模型看到什么），从它派生指标不可能与事实不一致。

这里只做聚合，不产生新的持久化：`SessionMetrics.from_events()` 是纯函数，任何时候都能
对历史会话重算——包括上线新指标之后对老数据回填。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from universal_agent.agent.context.session.events import (
    SessionEvent,
    SessionEventType,
    TurnEndReason,
)
from universal_agent.agent.intelligence.contracts.types import AssistantMessage, StrictModel, Usage


class SessionMetrics(StrictModel):
    turns_started: int = 0
    turns_completed: int = 0
    turns_aborted: int = 0
    turns_failed: int = 0
    steps: int = 0
    assistant_messages: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    approvals_asked: int = 0
    approvals_denied: int = 0
    retries: int = 0
    usage: Usage = Usage()

    @classmethod
    def from_events(cls, events: Iterable[SessionEvent]) -> SessionMetrics:
        metrics = cls()
        usage = Usage()
        for event in events:
            match event.type:
                case SessionEventType.TURN_START:
                    metrics.turns_started += 1
                case SessionEventType.TURN_END:
                    reason = str(event.data.get("reason", ""))
                    if reason == TurnEndReason.COMPLETED:
                        metrics.turns_completed += 1
                    elif reason == TurnEndReason.ABORTED:
                        metrics.turns_aborted += 1
                    else:
                        metrics.turns_failed += 1
                case SessionEventType.STEP_START:
                    metrics.steps += 1
                case SessionEventType.ASSISTANT_MESSAGE:
                    metrics.assistant_messages += 1
                    raw = event.data.get("usage")
                    if isinstance(raw, dict):
                        usage = usage + Usage.model_validate(raw)
                case SessionEventType.TOOL_CALL:
                    metrics.tool_calls += 1
                case SessionEventType.TOOL_RESULT:
                    if event.tool_result_code() is not None:
                        metrics.tool_errors += 1
                case SessionEventType.APPROVAL_ASKED:
                    metrics.approvals_asked += 1
                case SessionEventType.APPROVAL_DECIDED:
                    if event.data.get("approved") is False:
                        metrics.approvals_denied += 1
                case SessionEventType.LLM_RETRY:
                    metrics.retries += 1
        metrics.usage = usage
        return metrics


def assistant_text(events: Sequence[SessionEvent]) -> str:
    """按时间拼接所有 assistant 文本，用于导出会话记录。"""
    parts: list[str] = []
    for event in events:
        if event.type is not SessionEventType.ASSISTANT_MESSAGE:
            continue
        message = event.message()
        if isinstance(message, AssistantMessage):
            parts.append(message.text)
    return "\n".join(part for part in parts if part)
