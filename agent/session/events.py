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
    compaction/summary 事件记录"摘要内容 + 遮蔽区间 + shadow price"（仅审计）
    → 紧跟一条 user/message 事件，带 {op:'replace', startSeq, endSeq}
    → [startSeq, endSeq] 区间在模型视图中消失
    → 这条 user/message 的文本出现在 startSeq 的位置
    → 日志本身一条都没删

本模块实现的机制（与 Harness 对应）：
    1. SessionEvent：带自增 seq 的事件（对应 Harness SessionEvent）
    2. Session.append()：唯一写入口，只追加（对应 session.append）
    3. ReplaceOp + surface_op：遮蔽指令（对应 surfaceOp: replace）
    4. Session.derive_messages()：日志 → 模型可见消息（对应 deriveMessages()）
    5. 压缩四事件事务：start → summary → user/message(replace) → end
       （对应 Harness commitCompactionBody 的完整 bracket）

刻意保留的 Harness 特性：
    - tool/call 与 tool/result 分开记录：前者是"模型请求执行"的事实，
      后者是"执行结算后"的事实。模型视图只用后者 + assistant 的 tool_calls。
    - 事件只追加、永不修改。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

from ..llm.base import LLMResponse, Message, ToolCall, TokenUsage
from ..request import RequestContext, RequestHeader, fold_request_header
from ..turn import TurnEnd, TurnUsage, accumulate_turn_usage

# 记忆事件的取代键：同 key 的这类事件，投影时只保留最后一条。
MEMORY_SUPERSEDE_KEY = "memory"


class EventSink(Protocol):
    """事件落盘的接缝。Session 只要求"能追加一条事件"，不关心是文件、数据库还是网络。

    这个接口只有 append 一个方法，是刻意的：日志的写入语义就是"追加"，
    多一个 update/delete 就等于邀请调用方去改写历史。
    """

    def append(self, event: "SessionEvent") -> None: ...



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
        user/message       用户输入（压缩摘要也走这个类型，带 surface_op）
        assistant/message  模型输出（可能带 tool_calls）
        tool/call          模型请求执行某工具（执行流水线的入口事实）
        tool/result        工具执行结算后的结果（写回模型视图的事实）
        request/header     请求头快照（这次请求在什么配置/工具集下构造）
        request/context    路由元信息（provider/model/系统提示指纹）
        memory/baseline    记忆基线（首次进入上下文，受保护不进压缩）
        memory/update      记忆完整替换（文件变了，受保护）
        compaction/start   压缩开始（拿锁，仅记录）
        compaction/summary 摘要结果 + 被遮蔽区间 + shadow price（仅记录）
        compaction/end     压缩结束（释放锁，可带 error）

    surface_op 只会出现在"替代性事件"上——目前就是压缩产生的那条
    user/message：它声明"我从 start_seq 开始接管到 end_seq 为止的视图"。

    payload 存放非消息类事件的附加数据（header/context/reason）。
    它是 dict，不是深度不可变的；append 后约定不再修改（浅层约定）。

    protected 标记"永不参与压缩遮蔽"的事件。记忆基线必须受保护：
    它在日志最前面，而压缩区间正是从最老的开始选——不保护就等于
    把记忆压没了，而且不报错，只会表现为"模型突然忘了用户是谁"。

    supersedes 标记"同一类事件里，后来者取代前者"。记忆更新是追加式的，
    但模型不该同时看到新旧两份基线——两份同时在上下文里，既浪费 token
    又会让模型把两套规则叠起来执行。所以投影时同 key 只保留最后一条。
    这条规则不能靠 surface_op（区间遮蔽）表达：update 追加在尾部，
    要遮蔽的是头部那条，中间隔着正常对话，区间遮蔽会连对话一起吞掉。
    """

    seq: int
    kind: str
    message: Message | None = None
    tool_call: ToolCall | None = None
    surface_op: ReplaceOp | None = None
    payload: dict[str, Any] | None = None
    protected: bool = False
    supersedes: str | None = None


class Session:
    """append-only 事实日志。

    不变式（tests 会逐条守住）：
        1. 事件只追加，seq 严格自增，任何方法都不修改已有事件。
        2. derive_messages() 是纯投影：不改日志、无副作用、可重复调用。
        3. 被遮蔽的事件仍在日志中（可回放），只是模型看不到。
    """

    def __init__(
        self,
        sink: Optional[EventSink] = None,
        request_key: Optional[str] = None,
    ) -> None:
        self._events: list[SessionEvent] = []
        self._sink = sink
        # 路由亲和键是**会话的属性**，不是 Agent 的属性：恢复会话时沿用同一个值，
        # 才符合"这一串请求属于同一次对话"的事实。下次请求能不能命中 KV cache
        # 是另一回事（前缀变了就是变了），但路由不该因为重启而漂移。
        self.request_key: str = request_key or uuid.uuid4().hex[:16]
        # 增量折叠缓存（对应 Harness 的 headerFold/headerFoldSeq）：
        # 每次只需折叠新增的事件，而不是全量重扫。
        self._header_fold: Optional[RequestHeader] = None
        self._header_fold_seq: int = 0
        # surface 版本号：每次 replace 遮蔽执行 +1。它变化意味着"模型视图的
        # 历史被改写过"，前缀不可能再复用 → 必须开新 series（Harness 同款判断）。
        self._surface_generation: int = 0
        # 最近一次恢复时做的修复（仅内存，不持久化）。
        # 类型是 repair.RepairReport；用 Any 是为了不让 session 反向依赖 repair
        # （repair 依赖 session，互相 import 会成环）。
        self.repair_report: Any = None

    # ---------- 写入（唯一入口：append） ----------

    def _append(self, event: SessionEvent) -> SessionEvent:
        # 先落盘、成功后才进内存。顺序反过来的话，写失败会留下
        # "内存里有、磁盘上没有"的事件——而"模型可见即已记录"这条
        # 不变式一旦破了，replay 出来的会话就和真实的不是同一个。
        #
        # 代价是 seq 必须先算好（它依赖 len(_events)，此时还没 append，正好）。
        if self._sink is not None:
            self._sink.append(event)
        self._events.append(event)
        return event

    def append_user(self, content: str) -> SessionEvent:
        return self._append(
            SessionEvent(seq=self._next_seq(), kind="user/message", message=Message(role="user", content=content))
        )

    def append_assistant(self, response: LLMResponse) -> SessionEvent:
        """记录模型输出。usage 一并入日志——用量是事实，必须可回放。

        Harness 的 assistant/message 事件同样携带 usage；计量器从日志折算出
        锚点，而不是把锚点存在内存里。差别在于：重启/恢复后，内存丢了，
        日志还在。
        """
        payload: dict[str, Any] = {}
        if response.usage is not None:
            payload["usage"] = response.usage
        if response.finish_reason is not None:
            # finish_reason 也是事实：是正常说完（stop）、要调工具（tool_calls），
            # 还是被输出上限截断（length）。截断是最常见的隐性故障之一，
            # 没有这条记录，事后只能看到"回答突然半截"却无从判断。
            payload["finish_reason"] = response.finish_reason
        return self._append(
            SessionEvent(
                seq=self._next_seq(),
                kind="assistant/message",
                message=Message(
                    role="assistant",
                    content=response.content,
                    tool_calls=list(response.tool_calls),
                ),
                payload=payload or None,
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

    def append_synthetic_tool_result(
        self, call: ToolCall, content: str, code: str
    ) -> SessionEvent:
        """崩溃恢复补写的工具结果。**必须与真实结果可区分**。

        为什么不能直接复用 append_tool_result：审计时"这个工具返回了错误"
        和"我们根本不知道这个工具做了什么"是两件完全不同的事。
        前者是工具的事实，后者是日志的缺口。混在一起，
        统计"工具失败率"就会把崩溃也算进去，而排查副作用时会漏掉真正危险的那些。

        所以 payload 里留 `synthetic: True` 和错误码，内容也按错误处理
        （加 [错误] 前缀），让模型知道这条不是工具自己说的。
        """
        return self._append(
            SessionEvent(
                seq=self._next_seq(),
                kind="tool/result",
                message=Message(
                    role="tool", content=f"[错误] {content}", tool_call_id=call.id
                ),
                payload={"synthetic": True, "code": code},
            )
        )

    # ---------- 记忆（跨会话知识进入上下文的唯一通道） ----------

    def append_memory_baseline(
        self,
        text: str,
        digest: str,
        record_count: int = 0,
        omitted: int = 0,
        omitted_keys: Optional[list[str]] = None,
    ) -> SessionEvent:
        """记忆基线：把它写成一条 `protected` 的 user/message。

        为什么是 user/message 而不是 system？
        system 是产品人格与硬规则，记忆是"关于这个工作区的事实"——
        它随时可能因为人改文件而变化。放进 system 会让变化直接影响
        所有请求的第一条消息；做成消息则它只是历史的一部分，
        变化可以用"追加一条新基线"表达，而不是重写开头。

        为什么带 digest？
        下次启动时用 digest 判断"文件变没变"。没有它，要么每次都重复注入，
        要么每次都得重读全文再比对文本。
        """
        return self._append(
            SessionEvent(
                seq=self._next_seq(),
                kind="memory/baseline",
                message=Message(role="user", content=text),
                payload={
                    "digest": digest,
                    "record_count": record_count,
                    "omitted": omitted,
                    "omitted_keys": list(omitted_keys or []),
                },
                protected=True,
                supersedes=MEMORY_SUPERSEDE_KEY,
            )
        )

    def append_memory_update(
        self,
        text: str,
        digest: str,
        previous_digest: str,
        record_count: int = 0,
        omitted: int = 0,
        omitted_keys: Optional[list[str]] = None,
    ) -> SessionEvent:
        """记忆变更：追加一条**完整替换**语义的新基线。

        为什么不是"只追加变化的条目"（增量补丁）？
        补丁需要算 diff，而 diff 一旦算错（某条被删了、顺序变了），
        后续所有轮次都会带着一个错位的记忆视图，且无从发现。
        全量替换的语义是"以我为准"，容错得多——代价是重复的字节，
        但记忆本身很小（预算 8KB），这个代价可以接受。

        渲染文本里已经写了"以下替换此前所有记忆"，所以模型不会
        误以为新旧两份同时有效。但光靠措辞不够——两份文本本身还在
        上下文里，白花 token。所以这条事件带 supersedes 标记，
        投影时把旧的记忆事件过滤掉（见 derive_messages）。
        """
        # 视图确实被改写了（旧基线从头部消失），series 必须重置。
        # 不重置的话，provider 会以为"前缀没变"，而实际请求的第一个
        # 消息已经换了内容——缓存全部落空，series 边界也就失真了。
        self._surface_generation += 1
        return self._append(
            SessionEvent(
                seq=self._next_seq(),
                kind="memory/update",
                message=Message(role="user", content=text),
                payload={
                    "digest": digest,
                    "previous_digest": previous_digest,
                    "record_count": record_count,
                    "omitted": omitted,
                    "omitted_keys": list(omitted_keys or []),
                },
                protected=True,
                supersedes=MEMORY_SUPERSEDE_KEY,
            )
        )

    def memory_digest(self) -> Optional[str]:
        """最近一次记忆事件的指纹。None 表示还没注入过基线。"""
        for event in reversed(self._events):
            if event.kind in ("memory/baseline", "memory/update") and event.payload is not None:
                return event.payload.get("digest")
        return None

    # ---------- 压缩事务（对应 Harness 的 compaction 四事件） ----------

    def append_compaction_start(
        self,
        compaction_id: str,
        turn: Optional[int] = None,
        source_command_id: Optional[str] = None,
    ) -> SessionEvent:
        """压缩开始：拿锁。仅记录，不进模型视图。

        对应 Harness 的 `compaction/start`：日志里有它，就说明有一次压缩
        正在进行。若进程在此崩溃，日志会留下一个没有配对的 start——
        这正是"可检测的半途事务"，比内存锁更可靠。
        """
        payload: dict[str, Any] = {"compaction_id": compaction_id, "turn": turn}
        if source_command_id is not None:
            payload["source_command_id"] = source_command_id
        return self._append(SessionEvent(seq=self._next_seq(), kind="compaction/start", payload=payload))

    def append_compaction_summary(
        self,
        compaction_id: str,
        summary: str,
        shadowed_range: tuple[int, int],
        shadowed_seqs: list[int],
        shadowed_token_count: int,
        provider: str = "",
        model: str = "",
    ) -> SessionEvent:
        """摘要完成：仅记录，**不带 surface_op、不携带 message**。

        这是 Harness 一个容易看错的细节：`compaction/summary` 本身
        **不执行**遮蔽。它记录三件事——摘要内容、被遮蔽区间、被遮蔽的
        启发式 token 价（shadow price）。真正的遮蔽由紧跟其后的一条
        `user/message` 事件完成。

        为什么要拆成两条？因为两者的"性质"不同：
            compaction/summary  是**审计事实**（谁、用什么模型、压了多少）
            user/message        是**模型视图的一部分**（摘要要以用户口吻
                                向模型交代"以下是之前的背景"）
        合在一起会让"一段历史被替换成一段文本"这件事失去审计留痕。
        """
        return self._append(
            SessionEvent(
                seq=self._next_seq(),
                kind="compaction/summary",
                payload={
                    "compaction_id": compaction_id,
                    "summary": summary,
                    "shadowed_range": shadowed_range,
                    "shadowed_seqs": list(shadowed_seqs),
                    # shadow price：用固定启发式定价，保证投影折叠 O(1) 自洽
                    "shadowed_token_count": shadowed_token_count,
                    "provider": provider,
                    "model": model,
                },
            )
        )

    def append_compaction_replace(
        self,
        content: str,
        start_seq: int,
        end_seq: int,
        source_event_seqs: Optional[list[int]] = None,
    ) -> SessionEvent:
        """执行遮蔽：一条 `user/message` 携带 replace 指令。

        对应 Harness `commitCompactionBody()` 里紧跟 summary 的那次 append：
            session.append('user/message', checkpointMessage,
                           { surfaceOp: {op:'replace', startSeq, endSeq},
                             sourceEventSeqs: [start, summary, ...shadowed] })
        `source_event_seqs` 让"这次替换由哪些事件导致"可追溯。
        """
        self._surface_generation += 1
        payload: dict[str, Any] = {
            "shadowed_range": (start_seq, end_seq),
            "source_event_seqs": list(source_event_seqs or []),
        }
        return self._append(
            SessionEvent(
                seq=self._next_seq(),
                kind="user/message",
                message=Message(role="user", content=content),
                surface_op=ReplaceOp(start_seq=start_seq, end_seq=end_seq),
                payload=payload,
            )
        )

    def append_compaction_end(self, compaction_id: str, error: Optional[str] = None) -> SessionEvent:
        """压缩结束：释放锁。error 非空表示这次尝试失败（日志仍保留半截事实）。"""
        payload: dict[str, Any] = {"compaction_id": compaction_id}
        if error is not None:
            payload["error"] = error
        return self._append(SessionEvent(seq=self._next_seq(), kind="compaction/end", payload=payload))

    def append_summary_with_replace(
        self,
        summary: str,
        start_seq: int,
        end_seq: int,
        compaction_id: str = "",
    ) -> SessionEvent:
        """便捷封装：一次性写完 Harness 的完整压缩事务。

        顺序严格为 start → summary → user/message(replace) → end。
        Harness 里 start 与 end 之间还夹着异步的摘要调用（可能失败），
        我们在这里同步完成，所以四个事件相邻——但形状完全一致，
        因此回放/审计代码不需要为"教学版"写特例。
        """
        cid = compaction_id or f"c-{self._next_seq()}"
        start_seq_event = self.append_compaction_start(cid)
        summary_event = self.append_compaction_summary(
            compaction_id=cid,
            summary=summary,
            shadowed_range=(start_seq, end_seq),
            shadowed_seqs=list(range(start_seq, end_seq + 1)),
            shadowed_token_count=0,
        )
        replace_event = self.append_compaction_replace(
            content=summary,
            start_seq=start_seq,
            end_seq=end_seq,
            source_event_seqs=[start_seq_event.seq, summary_event.seq],
        )
        self.append_compaction_end(cid)
        return replace_event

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

    # ---------- Turn / Step 生命周期 ----------
    #
    # 这四个事件都**不带 message**，所以天然不进模型视图、不计入 token 计量
    # （见 token_meter._fold_event 的 `if ev.message is None: return`）。
    # 它们只回答三个日志层面才能回答的问题：
    #     这一轮从哪到哪？怎么结束的？一共花了多少？
    #
    # seq 的顺序不是装饰，是语义（tests/test_turn.py 会逐条守住）：
    #     turn/start → [step/start → 请求+工具 → step/end] × N → turn/end
    # turn/end 必须最后一条：它是"这轮已收尾"的唯一凭据，
    # 中途崩溃留下的悬空 turn/start 正是靠"没有 turn/end"被识别出来的。

    def append_turn_start(self, turn: int) -> SessionEvent:
        return self._append(
            SessionEvent(seq=self._next_seq(), kind="turn/start", payload={"turn": turn})
        )

    def append_step_start(self, turn: int, step: int) -> SessionEvent:
        return self._append(
            SessionEvent(
                seq=self._next_seq(), kind="step/start", payload={"turn": turn, "step": step}
            )
        )

    def append_step_end(
        self, turn: int, step: int, end: Optional["TurnEnd"] = None
    ) -> SessionEvent:
        """关闭一个 step。

        end 为 None 表示"这一步正常走完了"，与 Harness 的 step/end 载荷一致。
        带 end 的是我们的扩展：异常路径下能把"哪一步挂了、为什么"落在日志里，
        否则只能看到 turn/end 的 error，丢掉粒度。
        """
        payload: dict[str, Any] = {"turn": turn, "step": step}
        if end is not None:
            payload["reason"] = end.to_payload()
        return self._append(SessionEvent(seq=self._next_seq(), kind="step/end", payload=payload))

    def append_turn_end(
        self, turn: int, end: "TurnEnd", usage: Optional["TurnUsage"] = None
    ) -> SessionEvent:
        """关闭一轮，并就地记下这轮的聚合用量。

        为什么把用量写进 turn/end 而不是另起一条事件：
        用量是"这一轮"的属性，跟结束原因同生共死。拆成两条事件后，
        任何只看 turn/end 的消费者（报表、审计、恢复）都会漏掉用量。

        为什么键叫 `turn_usage` 而不是 `usage`：
        assistant/message 的 payload["usage"] 是"这一次调用"的用量（对象），
        这里是"整轮聚合"（dict）。同名不同物会让所有"找 usage"的代码
        （重放、报表、测试）把两种东西混在一起数——这是个真实的坑，
        不是命名洁癖。改名的代价只是一行，混用的代价是静默算错。
        """
        payload: dict[str, Any] = {"turn": turn, "reason": end.to_payload()}
        if usage is not None:
            payload["turn_usage"] = usage.to_payload()
        return self._append(SessionEvent(seq=self._next_seq(), kind="turn/end", payload=payload))

    # ---------- 读取 ----------

    @property
    def events(self) -> list[SessionEvent]:
        """完整日志的快照（包括被遮蔽的事件）。只读用途。"""
        return list(self._events)

    def __len__(self) -> int:
        return len(self._events)

    def next_turn(self) -> int:
        """下一轮的编号。

        **从日志算，不用内存计数器**。理由：Phase 12 要从磁盘恢复会话，
        如果轮次号存在对象里，恢复后就只能从 1 重来——日志里出现两个 turn 1，
        按轮聚合、按轮审计全部错位。日志是唯一权威，编号也必须能从它重建。
        """
        last = 0
        for ev in self._events:
            if ev.kind == "turn/start" and ev.payload:
                last = max(last, int(ev.payload.get("turn", 0)))
        return last + 1

    def turn_usage(self, turn: int) -> TurnUsage:
        """聚合某一轮的用量。

        区间从该轮的 turn/start 起，到下一个 turn/start（或日志尾）为止。
        用"下一个 turn 开头"而不是"本 turn 的 turn/end"作为右边界，
        是为了让它在 turn 还没收尾时也能算出当前值——
        中断处理、进度显示都需要"现在花了多少"这种中途读数。
        """
        start_seq: Optional[int] = None
        for ev in self._events:
            if ev.kind == "turn/start" and ev.payload and ev.payload.get("turn") == turn:
                start_seq = ev.seq
                break
        if start_seq is None:
            return TurnUsage()

        usages: list[Optional[TokenUsage]] = []
        steps = 0
        for ev in self._events:
            if ev.seq <= start_seq:
                continue
            if ev.kind == "turn/start":
                break
            if ev.kind == "assistant/message":
                steps += 1
                usages.append((ev.payload or {}).get("usage"))
        return accumulate_turn_usage(usages, steps)

    def turn_ends(self) -> dict[int, TurnEnd]:
        """所有已收尾轮次的结束原因。用于审计与恢复。"""
        out: dict[int, TurnEnd] = {}
        for ev in self._events:
            if ev.kind == "turn/end" and ev.payload:
                out[int(ev.payload["turn"])] = TurnEnd.from_payload(ev.payload["reason"])
        return out

    def dangling_turn(self) -> Optional[int]:
        """返回"开了头却没有 turn/end"的轮次号。

        这是崩溃检测：进程在某一轮中途死掉，日志最后会留下 turn/start
        而没有对应的 turn/end。恢复时据此判断"上一次没走完"。
        """
        open_turns: list[int] = []
        for ev in self._events:
            if not ev.payload:
                continue
            if ev.kind == "turn/start":
                open_turns.append(int(ev.payload["turn"]))
            elif ev.kind == "turn/end":
                turn = int(ev.payload["turn"])
                if turn in open_turns:
                    open_turns.remove(turn)
        return open_turns[-1] if open_turns else None

    def message_event_seqs(self) -> list[int]:
        """按模型可见顺序返回"携带消息"的事件 seq。

        为什么需要它：replace 的区间是**事件 seq**，而日志里还夹着
        request/header、tool/call、compaction/* 等非消息事件。用"第 0 条消息"
        当地址会算错区间——压缩会只遮住半截。这个方法把"消息序号"翻译成 seq。

        注意：携带 replace 的那条 user/message 也算消息节点（它就是摘要本身
        在视图里的位置），所以不能被排除——否则它会被当成"非消息"而错位。
        """
        return [ev.seq for ev in self._events if ev.message is not None]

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

    # ---------- 持久化接缝 ----------

    @classmethod
    def restore(
        cls, events: list[SessionEvent], request_key: Optional[str] = None
    ) -> "Session":
        """从磁盘日志重建一个 Session。

        两个必须重建的派生状态，漏掉任何一个都会"看起来正常但行为不对"：

        1. **surface_generation**。它原本是内存计数器，每次 replace / 记忆替换 +1。
           恢复后如果还是 0，Agent 的 `surface_changed` 判断永远为 False，
           于是"压缩改写过历史"这个 series 边界不会记录，前缀缓存的账全错。
           所以它必须能从事件本身推出来（见 `view_generation`）。

        2. **header 折叠游标**。`_header_fold_seq` 保持 0，让第一次
           `request_header()` 把全部历史折叠一遍——这正是我们想要的，
           因为恢复后内存里的 baseline 是空的。
        """
        session = cls(request_key=request_key)
        session._events = list(events)
        session._surface_generation = view_generation(session._events)
        return session

    def attach_sink(self, sink: EventSink) -> None:
        """挂上落盘通道。只影响此后追加的事件，不回溯写历史。

        `restore()` 出来的 Session 必须走这条路挂 sink：如果在构造时直接传，
        加载阶段每读一条就会写回去一条，日志会被自己写两遍。
        """
        self._sink = sink

    def detach_sink(self) -> None:
        """摘掉落盘通道（关闭文件前调用）。此后追加只进内存。"""
        self._sink = None

    def close(self) -> None:
        """关闭底层存储（释放文件锁、关文件）。

        不关也能跑，但同一进程内再次打开同一会话会撞上自己的锁——
        那不是锁坏了，是上一份句柄还活着。
        """
        sink, self._sink = self._sink, None
        closer = getattr(sink, "close", None)
        if callable(closer):
            closer()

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

        # 被取代的事件（记忆的旧基线）：同一 key 只让最后一条进入视图。
        # 这不能用 surface_op 表达——update 追加在尾部，要遮的是头部那条，
        # 中间隔着正常对话，区间遮蔽会把对话一起吞掉。
        latest_by_key: dict[str, int] = {}
        for ev in self._events:
            if ev.supersedes is not None:
                latest_by_key[ev.supersedes] = ev.seq
        hidden.update(
            ev.seq
            for ev in self._events
            if ev.supersedes is not None and ev.seq != latest_by_key[ev.supersedes]
        )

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
        """当前模型可见的**消息节点** seq 集合（供测试与调试用）。

        只统计携带 message 的事件——compaction/start、compaction/summary、
        compaction/end 都是 log-only 的审计事实，它们不在模型视图里。
        把"日志里有"和"模型看得见"混为一谈，是读这类系统最常见的误解。
        """
        hidden: set[int] = set()
        for ev in self._events:
            if ev.surface_op is not None:
                hidden.update(range(ev.surface_op.start_seq, ev.surface_op.end_seq + 1))
        latest_by_key: dict[str, int] = {}
        for ev in self._events:
            if ev.supersedes is not None:
                latest_by_key[ev.supersedes] = ev.seq
        hidden.update(
            ev.seq
            for ev in self._events
            if ev.supersedes is not None and ev.seq != latest_by_key[ev.supersedes]
        )
        return {ev.seq for ev in self._events if ev.message is not None} - hidden


def view_generation(events: "list[SessionEvent] | tuple[SessionEvent, ...]") -> int:
    """从事件日志推出 surface 版本号（视图被改写了几次）。

    为什么不能"恢复后从 0 开始"：这个数字唯一的用途是和上一次请求时的值比较，
    判断"历史有没有被改写"。恢复后从 0 开始，而日志里其实已经压过 3 次，
    第一次比较就得出"没变"——于是这次请求不记 series 边界，
    而实际上模型看到的历史和第 3 次压缩后完全不同。

    计数口径必须和写入路径严格一致：
        `append_compaction_replace()`  每次 +1（有 surface_op）
        `append_memory_update()`       每次 +1（旧基线从视图里消失）
    两条都要数，少一条就会在"恢复 + 再压缩"的组合下漂移。
    """
    generation = 0
    for ev in events:
        if ev.surface_op is not None:
            generation += 1
        if ev.kind == "memory/update":
            generation += 1
    return generation
