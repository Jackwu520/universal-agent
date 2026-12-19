"""运行时推给 UI 的事件载荷。

与 `session/events.py` 的区别必须说清楚，否则会长出两套重复模型：

- **Session 事件是事实**：落盘、可恢复、决定下一次请求的上下文。只有它能进 LLM prompt。
- **运行时事件是广播**：不落盘、可丢、只影响"用户此刻看到什么"。

所以 token 增量只走这里（每个 token 都落盘是不可接受的），而 `assistant/message` 两边都有：
先落盘（事实），再广播一份（展示）。这不是冗余，是两个不同的消费者。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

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
    # 非 COMPLETED 结束时 text 为半成品，前端据此渲染"未完成"提示。
    partial: bool = False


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


class TurnStopDecision(StrEnum):
    """`agent/turn-stopping` 的三个答案。

    只有三个，且都有明确的下一个动作：

    - `CONTINUE`：**按模型自报处理**——无工具调用就结束 turn、有工具调用就继续执行。
      这是默认值，也是零监听者时的行为，所以插口没接线时等于不存在。
    - `NUDGE`：不结束。把 `notes` 塞进下一步的 system 再给模型一次机会。它**不是**
      拒绝，所以不能用异常表达——异常在 `_drive` 里是"这一步进不来"。
    - `STOP`：结束，且如实报 `BLOCKED` + 原因。用它在"模型说完了，但目标没完成"
      时把结论落成可归因的失败，而不是伪装成正常完成。
    """

    CONTINUE = "continue"
    NUDGE = "nudge"
    STOP = "stop"


@dataclass(frozen=True, slots=True)
class TurnStopGate:
    """`agent/turn-stopping` 的载荷：这一步产出之后，"turn 结束了吗"的问询。

    和 `StepGate` 的分工必须说清楚，否则会长出两套"要不要继续"：

    - `agent/pre-step` 问的是"这一步**能不能进**"（进来之前，拒绝用抛异常）；
    - `agent/turn-stopping` 问的是"这一步之后**该不该结束**"（产出之后，判定用返回值）。

    为什么需要第二个插口：结束判定原本只有一个来源——模型自己不再要工具调用。
    这让"提前宣布完成"（目标还开着就收工）与"无限打磨"（反复说自己完成了却还在
    加活）都无法被纠正，而唯一能拦住 loop 的是 `max_steps`——一个事后才知道的
    预算，不是"现在就该停"的判断。

    `finish` 是 `FinishReason` 的字符串值（`stop` / `tool_calls` / `max_tokens` / …），
    用字符串而不是枚举：策略常写在装配层，那里不该为了读一个字段而 import
    智能层的类型。`tool_calls` 是**本步**的工具调用数：0 表示模型想收工了，
    这正是最需要被审视的那一刻。
    """

    session_id: str
    turn: int
    step: int
    tool_calls: int
    finish: str
    decision: TurnStopDecision = TurnStopDecision.CONTINUE
    notes: tuple[str, ...] = ()
    reason: str = ""


# 事件名常量：字符串散落在各处时，改名字等于全仓 grep。
EVENT_TURN_START = "agent/turn-start"
EVENT_STEP_START = "agent/step-start"
# 与上面不同：这一条是**决策链**（`bus.waterfall`），不是广播。名字放一起，
# 因为对扩展作者来说它们都是"agent 的生命周期插口"，区别只在派发档位。
EVENT_AGENT_PRE_STEP = "agent/pre-step"
# 同样是**决策链**，不是广播：handler 的返回值就是"turn 结束了吗"的判定
# （`TurnStopDecision`）。用 `emit` 发它等于把判定变成旁听——模型照样收工，
# 策略说什么都没人执行。
EVENT_AGENT_TURN_STOPPING = "agent/turn-stopping"
EVENT_CHUNK = "agent/chunk"
EVENT_ASSISTANT = "agent/assistant"
EVENT_TOOL_START = "agent/tool-start"
EVENT_TOOL_FINISH = "agent/tool-finish"
EVENT_COMPACTED = "agent/compacted"
EVENT_DRIFT = "agent/drift"
EVENT_NOTICE = "agent/notice"
EVENT_LLM_TRACE = "agent/llm-trace"
EVENT_TURN_END = "agent/turn-end"
