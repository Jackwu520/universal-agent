"""运行时推给 UI 的事件载荷。

与 `session/events.py` 的区别必须说清楚，否则会长出两套重复模型：

- **Session 事件是事实**：落盘、可恢复、决定下一次请求的上下文。只有它能进 LLM prompt。
- **运行时事件是广播**：不落盘、可丢、只影响"用户此刻看到什么"。

所以 token 增量只走这里（每个 token 都落盘是不可接受的），而 `assistant/message` 两边都有：
先落盘（事实），再广播一份（展示）。这不是冗余，是两个不同的消费者。
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import Field

from universal_agent.agent.context.session.events import TurnEndReason
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    JsonValue,
    StreamChunk,
    StrictModel,
    Usage,
)
from universal_agent.extensions.capabilities.contracts.types import ToolOutcome
from universal_agent.security.policy.permission import Decision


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


@dataclass(frozen=True, slots=True)
class StepGate:
    """`agent/pre-step` 的载荷：一次 step **还没有进入**时的问询。

    这是"turn 可以有零个 step"的实现点。没有监听者时它什么也不做（waterfall 原样
    返回），所以插口本身零成本；有监听者时，抛异常就是拒绝——被拒绝的那一步
    `step/start` 不会写，`turn/end` 如实报 `steps=0`，而不是伪装成"跑了一步没产出"。

    `notes` 是**唯一**的改写通道：钩子可以把一句话塞进这一步的 system。它不是
    装饰——"计划还有 3 项没更新"这种提醒必须能进模型视野，而它一变 system 就会
    被 `_admit_system` 记成一条新事件，于是"模型这一步被告知了什么"依然可回放。
    """

    session_id: str
    turn: int
    step: int
    texts: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


# 事件名常量：字符串散落在各处时，改名字等于全仓 grep。
EVENT_TURN_START = "agent/turn-start"
EVENT_STEP_START = "agent/step-start"
# 与上面不同：这一条是**决策链**（`bus.waterfall`），不是广播。名字放一起，
# 因为对扩展作者来说它们都是"agent 的生命周期插口"，区别只在派发档位。
EVENT_AGENT_PRE_STEP = "agent/pre-step"
EVENT_CHUNK = "agent/chunk"
EVENT_ASSISTANT = "agent/assistant"
EVENT_TOOL_START = "agent/tool-start"
EVENT_TOOL_FINISH = "agent/tool-finish"
EVENT_COMPACTED = "agent/compacted"
EVENT_DRIFT = "agent/drift"
EVENT_NOTICE = "agent/notice"
EVENT_TURN_END = "agent/turn-end"
