"""Session：append-only 事件日志 + 投影（derive_messages）。

对应 DeepSeek Harness 的 packages/core/session：
- Harness 的 Session 是一个只追加的 SessionEvent 日志，
  "模型可见即已记录"——每一次发给模型的请求都必须能从日志重建。
- deriveMessages() 把日志"投影"成模型看到的 messages 列表。

为什么必须是"事件日志"而不是 list[Message]？

    list[Message] 的问题：它既是记录又是视图，两者混在一起。
    一旦你想做上下文压缩（删掉旧消息），你就不得不"改写历史"，
    于是 replay / resume / 调试 / 审计全都失去依据。

    事件日志的解法：历史永远不改写。压缩不是删除事件，
    而是"追加一条 replace 指令"，把某段序列从模型视图里遮蔽掉。
    原事件仍在日志里，可以回放、可以撤销、可以审计。

这就是 Harness compaction 的核心机制 surfaceOp: replace：
    compaction/summary 事件附带 {op:'replace', startSeq, endSeq}
    → [startSeq, endSeq] 区间在模型视图中消失
    → summary 出现在 startSeq 的位置
    → 日志本身一条都没删

本模块实现的机制（与 Harness 对应）：
    1. SessionEvent：带自增 seq 的事件（对应 Harness SessionEvent）
    2. Session.append()：唯一写入口，只追加（对应 session.append）
    3. ReplaceOp + surface_op：遮蔽指令（对应 surfaceOp: replace）
    4. Session.derive_messages()：日志 → 模型可见消息（对应 deriveMessages()）

刻意保留的 Harness 特性：
    - tool/call 与 tool/result 分开记录：前者是"模型请求执行"的事实，
      后者是"执行结算后"的事实。模型视图只用后者 + assistant 的 tool_calls。
    - 事件只追加、永不修改。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .llm import LLMResponse, Message, ToolCall
from .request import RequestContext, RequestHeader, fold_request_header


@dataclass(frozen=True)
class ReplaceOp:
    """遮蔽指令：把日志中 [start_seq, end_seq] 闭区间从模型视图里隐藏。

    对应 Harness 的 surfaceOp: {op: 'replace', startSeq, endSeq}。
    它不是删除——日志原样保留，只影响投影结果。
    """

    start_seq: int
    end_seq: int


@dataclass(frozen=True)
class SessionEvent:
    """日志中的一条事件。frozen = 追加之后不可变（append-only 的数据保证）。

    kind 与 Harness 的事件名对应：
        user/message       用户输入
        assistant/message  模型输出（可能带 tool_calls）
        tool/call          模型请求执行某工具（执行流水线的入口事实）
        tool/result        工具执行结算后的结果（写回模型视图的事实）
        request/header     请求头快照（这次请求在什么配置/工具集下构造）
        request/context    路由元信息（provider/model/系统提示指纹）

    surface_op 只会出现在"替代性事件"上（如 compaction 摘要）：
    它声明"我从 start_seq 开始接管到 end_seq 为止的视图"。

    payload 存放非消息类事件的附加数据（header/context/reason）。
    它是 dict，不是深度不可变的；append 后约定不再修改（浅层约定）。
    """

    seq: int
    kind: str
    message: Message | None = None
    tool_call: ToolCall | None = None
    surface_op: ReplaceOp | None = None
    payload: dict[str, Any] | None = None


class Session:
    """append-only 事实日志。

    不变式（tests 会逐条守住）：
        1. 事件只追加，seq 严格自增，任何方法都不修改已有事件。
        2. derive_messages() 是纯投影：不改日志、无副作用、可重复调用。
        3. 被遮蔽的事件仍在日志中（可回放），只是模型看不到。
    """

    def __init__(self) -> None:
        self._events: list[SessionEvent] = []
        # 增量折叠缓存（对应 Harness 的 headerFold/headerFoldSeq）：
        # 每次只需折叠新增的事件，而不是全量重扫。
        self._header_fold: Optional[RequestHeader] = None
        self._header_fold_seq: int = 0
        # surface 版本号：每次 replace 遮蔽执行 +1。它变化意味着"模型视图的
        # 历史被改写过"，前缀不可能再复用 → 必须开新 series（Harness 同款判断）。
        self._surface_generation: int = 0

    # ---------- 写入（唯一入口：append） ----------

    def _append(self, event: SessionEvent) -> SessionEvent:
        self._events.append(event)
        return event

    def append_user(self, content: str) -> SessionEvent:
        return self._append(
            SessionEvent(seq=self._next_seq(), kind="user/message", message=Message(role="user", content=content))
        )

    def append_assistant(self, response: LLMResponse) -> SessionEvent:
        return self._append(
            SessionEvent(
                seq=self._next_seq(),
                kind="assistant/message",
                message=Message(
                    role="assistant",
                    content=response.content,
                    tool_calls=list(response.tool_calls),
                ),
            )
        )

    def append_tool_call(self, call: ToolCall) -> SessionEvent:
        """记录"模型请求执行"这个事实。它不进入模型视图（模型已经
        通过 assistant 消息里的 tool_calls 知道了自己请求过什么），
        但审计/回放/重试都需要它——Harness 把 tool/call 单独记录也是这个原因。
        """
        return self._append(SessionEvent(seq=self._next_seq(), kind="tool/call", tool_call=call))

    def append_tool_result(self, call: ToolCall, content: str, is_error: bool = False) -> SessionEvent:
        text = f"[错误] {content}" if is_error else content
        return self._append(
            SessionEvent(
                seq=self._next_seq(),
                kind="tool/result",
                message=Message(role="tool", content=text, tool_call_id=call.id),
            )
        )

    def append_summary_with_replace(self, summary: str, start_seq: int, end_seq: int) -> SessionEvent:
        """写入压缩摘要，并声明接管 [start_seq, end_seq] 的视图。

        对应 Harness compaction 的 commitCompactionBody()：
        写 compaction/summary + surfaceOp replace。
        注意：没有删除任何旧事件，日志长度只增不减。
        """
        self._surface_generation += 1
        return self._append(
            SessionEvent(
                seq=self._next_seq(),
                kind="assistant/message",
                message=Message(role="assistant", content=summary),
                surface_op=ReplaceOp(start_seq=start_seq, end_seq=end_seq),
            )
        )

    def append_request_header(
        self, header: RequestHeader, reason: str, starts_series: bool = False
    ) -> SessionEvent:
        """记录一次请求头快照。对应 Harness 的 session.append('request/header')。

        reason 取值与 Harness 一致：
            initial  日志中的第一次请求
            resume   恢复会话后的第一次请求
            change   header 与上一次不同（配置/工具集变了）
            series   header 没变，但前缀域必须重置（如压缩改写了视图）

        只有 header 变化或 series 重置时才追加——header 不变时**不写日志**，
        这正是 Harness request-freeze 测试守住的行为（避免日志噪音，
        也避免"看起来每次都在变"的假象）。

        与 Harness 的细微差异：Harness 在 reason='series' 时不写 startsSeries
        字段（reason 本身已表明是边界）。我们显式置 True，让"每个边界都带
        标记"成为统一不变式，消费方不用记特例。
        """
        if reason == "series":
            starts_series = True
        ev = self._append(
            SessionEvent(
                seq=self._next_seq(),
                kind="request/header",
                payload={"header": header, "reason": reason, "starts_series": starts_series},
            )
        )
        return ev

    def append_request_context(self, context: RequestContext) -> SessionEvent:
        """记录路由元信息变化（provider/model/上下文窗口/系统提示指纹）。"""
        return self._append(
            SessionEvent(
                seq=self._next_seq(),
                kind="request/context",
                payload={"context": context},
            )
        )

    # ---------- 读取 ----------

    @property
    def events(self) -> list[SessionEvent]:
        """完整日志的快照（包括被遮蔽的事件）。只读用途。"""
        return list(self._events)

    def __len__(self) -> int:
        return len(self._events)

    @property
    def surface_generation(self) -> int:
        """视图版本号：每次 replace 遮蔽 +1。变化即意味着前缀域名失效。"""
        return self._surface_generation

    def request_header(self) -> Optional[RequestHeader]:
        """当前生效的请求头（增量折叠）。对应 Harness 的 session.requestHeader()。

        只折叠新增事件，避免每次请求都全量重扫日志。
        """
        if self._header_fold_seq < len(self._events):
            self._header_fold = fold_request_header(
                self._events[self._header_fold_seq :], self._header_fold
            )
            self._header_fold_seq = len(self._events)
        return self._header_fold

    def request_context(self) -> Optional[RequestContext]:
        """最近一次记录的请求上下文。"""
        for ev in reversed(self._events):
            if ev.kind == "request/context" and ev.payload is not None:
                return ev.payload["context"]
        return None

    def _next_seq(self) -> int:
        return len(self._events)

    # ---------- 投影 ----------

    def derive_messages(self) -> list[Message]:
        """把日志投影成模型可见的 messages。

        算法（对应 Harness deriveMessages() 的 surface 计算）：
        1. 收集所有 replace 指令 → 得到被遮蔽的 seq 集合；
           同时记录"摘要应出现在哪个位置"（start_seq）。
        2. 按 seq 顺序遍历：
           - 先检查：如果本 seq 是某个 replace 的起点，先插入摘要
             （即使起点事件本身被遮蔽，摘要也要出现在这个历史位置）；
           - 被遮蔽 → 跳过；
           - 摘要事件自身的 seq 位置 → 跳过（它已在起点处出现）；
           - 否则正常投影。
        """
        hidden: set[int] = set()
        summary_at: dict[int, SessionEvent] = {}  # start_seq -> 摘要事件

        for ev in self._events:
            if ev.surface_op is not None:
                hidden.update(range(ev.surface_op.start_seq, ev.surface_op.end_seq + 1))
                # 同一起点多次 replace 时，后写的接管（append-only 日志中最新指令生效）
                summary_at[ev.surface_op.start_seq] = ev

        messages: list[Message] = []
        emitted: set[int] = set()  # 已输出的摘要事件 seq

        for ev in self._events:
            # replace 起点：先插摘要，再处理本事件（起点可能同时被别的 replace 遮蔽）
            replacer = summary_at.get(ev.seq)
            if replacer is not None and replacer.seq not in hidden and replacer.message is not None:
                messages.append(replacer.message)
                emitted.add(replacer.seq)

            if ev.seq in hidden:
                continue
            # 摘要事件本体：已在起点位置输出过，跳过（若它本身被遮蔽则完全不输出）
            if ev.surface_op is not None:
                continue
            if ev.message is not None:
                messages.append(ev.message)

        # 兜底：start_seq 超出日志范围的摘要，追加在末尾（防御性，正常不会发生）
        for start_seq, replacer in summary_at.items():
            if replacer.seq not in emitted and replacer.seq not in hidden and start_seq >= len(self._events):
                if replacer.message is not None:
                    messages.append(replacer.message)
        return messages

    # ---------- 审计辅助 ----------

    def visible_seq_set(self) -> set[int]:
        """当前模型可见的 seq 集合（供测试与调试用）。"""
        hidden: set[int] = set()
        for ev in self._events:
            if ev.surface_op is not None:
                hidden.update(range(ev.surface_op.start_seq, ev.surface_op.end_seq + 1))
        return {ev.seq for ev in self._events} - hidden
