"""运行时推给 UI 的事件载荷。

与 `session/events.py` 的区别必须说清楚，否则会长出两套重复模型：

- **Session 事件是事实**：落盘、可恢复、决定下一次请求的上下文。只有它能进 LLM prompt。
- **运行时事件是广播**：不落盘、可丢、只影响"用户此刻看到什么"。

所以 token 增量只走这里（每个 token 都落盘是不可接受的），而 `assistant/message` 两边都有：
先落盘（事实），再广播一份（展示）。这不是冗余，是两个不同的消费者。
"""

from __future__ import annotations

from pydantic import Field

from universal_agent.agent.tools.types import ToolOutcome
from universal_agent.core.llm.types import (
    AssistantMessage,
    JsonValue,
    StreamChunk,
    StrictModel,
    Usage,
)
from universal_agent.core.policy.permission import Decision
from universal_agent.core.session.events import TurnEndReason


class TurnStarted(StrictModel):
    turn: int
    permission: str | None = None


class StepStarted(StrictModel):
    turn: int
    step: int


class ChunkEmitted(StrictModel):
    turn: int
    step: int
    chunk: StreamChunk


class AssistantEmitted(StrictModel):
    turn: int
    step: int
    message: AssistantMessage
    usage: Usage | None = None


class ToolStarted(StrictModel):
    turn: int
    step: int
    tool_call_id: str
    name: str
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class ToolFinished(StrictModel):
    turn: int
    step: int
    tool_call_id: str
    name: str
    outcome: ToolOutcome
    decision: Decision
    duration_ms: int = 0


class TurnFinished(StrictModel):
    turn: int
    reason: TurnEndReason
    steps: int
    text: str = ""
    usage: Usage = Field(default_factory=Usage)
    error: dict[str, JsonValue] | None = None
    cancel_cause: str | None = None
    interrupted: bool = False


class Compacted(StrictModel):
    """一次压缩完成。只广播，事实在 `compaction` 事件里。"""

    turn: int
    units: int
    before_chars: int
    after_chars: int


class DriftNoticed(StrictModel):
    """检测到"在原地打转"，并已经把提醒塞进了下一步的 prompt。

    只广播：这是运行时观察，不落盘。用户需要看到它——否则模型被纠正了，
    而人不知道它刚才跑偏过，也就无从判断该不该接手。
    """

    turn: int
    step: int
    code: str
    text: str


class NoticeRaised(StrictModel):
    """一条命令的执行结果，或任何"不属于对话、但用户该看到"的一句话。

    只广播。命令本身已经作为 user 消息落盘（用户确实打了那句话），
    结果不落盘的理由和漂移提醒一样：它不是模型说的话，进对话历史会污染上下文。
    """

    text: str
    source: str = "command"


# 事件名常量：字符串散落在各处时，改名字等于全仓 grep。
EVENT_TURN_START = "agent/turn-start"
EVENT_STEP_START = "agent/step-start"
EVENT_CHUNK = "agent/chunk"
EVENT_ASSISTANT = "agent/assistant"
EVENT_TOOL_START = "agent/tool-start"
EVENT_TOOL_FINISH = "agent/tool-finish"
EVENT_COMPACTED = "agent/compacted"
EVENT_DRIFT = "agent/drift"
EVENT_NOTICE = "agent/notice"
EVENT_TURN_END = "agent/turn-end"
