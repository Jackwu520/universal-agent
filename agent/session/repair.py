"""崩溃修复：把「进程死在中途」留下的开放区间补成合法日志。

对应 DeepSeek Harness 的 `packages/core/session/src/repair.ts`
（`openTurnClosers()` / `ToolCallRecovery` / `interruptedTurnClosers()`）。

为什么不能"发现没闭合就丢掉这一轮"？

    日志是事实。这一轮里可能已经执行过 `send_email`、`transfer_money`、
    `rm -rf`。把整轮丢掉，等于让系统假装那些副作用没发生——
    而模型的下一步决策正是基于"世界现在是什么状态"。

    所以修复的方向永远是**补全**，不是**抹除**：
        未结算的 tool_call  → 补一条 is_error 的 tool/result
        开着的 step         → 补 step/end
        开着的 turn         → 补 turn/end{interrupted}

为什么必须补 tool/result，而不是只补 turn/end？

    因为 provider 会校验 assistant 消息里的每个 tool_call 都有对应的 tool 消息。
    缺一条，下一次请求直接被 400 拒绝（"dangling tool call"）。
    这时你面对的是一个**永远打不开的会话**——修复的目的正是让它能继续用。

两种"未结算"不能用同一句话

    有 tool/call 事件、没有 tool/result：
        这个工具**真的开始执行了**，结果未知。它可能已经产生了副作用。
        提示模型："只读或幂等才可重试；可能有副作用时先核实外部状态或问用户。"
    只有 assistant 的 tool_call、连 tool/call 都没有：
        它**压根没开始**。可以放心重试。

    用同一句话会怎样？模型会对一个可能已经下过单的操作重试下单。
    这不是措辞问题，是资金问题。

这个模块只被恢复路径调用。运行中的 Agent 永远不会写 `interrupted`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from ..llm.base import ToolCall
from .events import Session, SessionEvent
from ..turn import TurnEnd, TurnEndKind

# 崩溃恢复用的两个错误码。对应 Harness 的 TOOL_OUTCOME_UNKNOWN / TOOL_NOT_STARTED。
TOOL_OUTCOME_UNKNOWN = "TOOL_OUTCOME_UNKNOWN"
TOOL_NOT_STARTED = "TOOL_NOT_STARTED"

# 给模型看的措辞。刻意写成"可执行的判断依据"，而不是"出错了"。
# 模型看到"出错了"只会道歉；看到"只读或幂等才可重试"才知道下一步做什么。
_CLOSER_TEXT = {
    True: (
        "这次工具调用已被记录为开始，但进程在结果写入前终止，执行结果未知。"
        "是否重试取决于该工具的性质：只读或幂等操作可以重试；"
        "可能产生副作用（写入、下单、发消息等）时，先核实外部状态或询问用户，"
        "不要盲目重试。"
    ),
    False: (
        "这次工具调用在记录为开始之前就被中断，并未执行。如仍然需要，请重试。"
    ),
}


@dataclass
class _PendingCall:
    call_id: str
    name: str
    turn: int
    step: int
    started: bool = False


@dataclass(frozen=True)
class RepairReport:
    """修复做了什么。给调用方打印/审计用——静默修复等于没有修复。"""

    turn: Optional[int] = None
    step: Optional[int] = None
    tool_results: int = 0
    events: list[SessionEvent] = field(default_factory=list)

    @property
    def repaired(self) -> bool:
        return bool(self.events)

    def describe(self) -> str:
        if not self.repaired:
            return "日志已平衡，无需修复"
        parts = [f"轮次 {self.turn}"]
        if self.step is not None:
            parts.append(f"步 {self.step}")
        if self.tool_results:
            parts.append(f"补 {self.tool_results} 条未知结果")
        return "崩溃修复：" + "，".join(parts)


def _scan(events: list[SessionEvent]) -> tuple[Optional[int], Optional[int], dict[str, _PendingCall]]:
    """扫一遍日志，得到"最后停在哪一轮哪一步、还欠哪些工具结果"。

    清空 pending 的三个时机（与 Harness 一致）：
        turn/start / turn/end  轮次边界，上一轮的欠账不该带进来
        step/end               这一步已收尾，说明工具都结算过了
    如果日志里出现"step 已结束但仍有 pending"，那是日志自相矛盾——
    保守做法是相信边界事件，清空。
    """
    open_turn: Optional[int] = None
    open_step: Optional[int] = None
    pending: dict[str, _PendingCall] = {}

    for ev in events:
        kind = ev.kind
        payload = ev.payload or {}

        if kind == "turn/start":
            open_turn = int(payload.get("turn", 0))
            open_step = None
            pending.clear()
        elif kind == "turn/end":
            open_turn = None
            open_step = None
            pending.clear()
        elif kind == "step/start":
            open_step = int(payload.get("step", 0))
        elif kind == "step/end":
            open_step = None
            pending.clear()
        elif kind == "assistant/message":
            # 模型提出调用 = 开始欠一条结果。此刻还没有 tool/call，
            # 所以 started=False —— 它可能压根没被执行。
            if ev.message is not None:
                for call in ev.message.tool_calls:
                    pending[call.id] = _PendingCall(
                        call_id=call.id,
                        name=call.name,
                        turn=open_turn or 0,
                        step=open_step or 0,
                    )
        elif kind == "tool/call":
            # 流水线真的开始跑了。这一步把"可能没执行"升级成"可能已产生副作用"。
            call = ev.tool_call
            if call is not None and call.id in pending:
                pending[call.id].started = True
        elif kind == "tool/result":
            if ev.message is not None and ev.message.tool_call_id:
                pending.pop(ev.message.tool_call_id, None)

    return open_turn, open_step, pending


def apply_interrupted_closers(session: Session) -> RepairReport:
    """把悬空的轮次/步骤/工具调用补成完整日志。

    顺序不能变：先补 tool/result，再 step/end，最后 turn/end。
    反过来会写出"turn 已结束、里面还飘着一条 tool/result"的日志——
    投影时那条结果会被当成下一轮的东西。
    """
    open_turn, open_step, pending = _scan(session.events)
    if open_turn is None:
        return RepairReport()

    written: list[SessionEvent] = []

    # 按 assistant 消息里的原始顺序补，保持 transcript 可读。
    for call in pending.values():
        event = session.append_synthetic_tool_result(
            ToolCall(id=call.call_id, name=call.name, arguments={}),
            _CLOSER_TEXT[call.started],
            TOOL_OUTCOME_UNKNOWN if call.started else TOOL_NOT_STARTED,
        )
        written.append(event)

    if open_step is not None:
        written.append(
            session.append_step_end(
                open_turn,
                open_step,
                TurnEnd(TurnEndKind.INTERRUPTED, detail="进程中断，恢复时补写"),
            )
        )

    written.append(
        session.append_turn_end(
            open_turn,
            TurnEnd(TurnEndKind.INTERRUPTED, detail="进程中断，恢复时补写"),
            session.turn_usage(open_turn),
        )
    )

    return RepairReport(
        turn=open_turn,
        step=open_step,
        tool_results=len(pending),
        events=written,
    )
