"""Compaction：上下文压缩（触发器 + 区间选择 + 事务）。

对应 DeepSeek Harness packages/compaction 下的两个包：

    compaction/                 词表与事务内核（CompactionResult、四事件协议）
    compaction-basic/           策略与触发（阈值、保留尾部、区间选择、摘要调用）
    compaction-tool-result-pruner/  无模型裁剪（见本文件末尾 ToolResultPruner）

为什么 Agent 需要压缩？

    上下文窗口是有限资源，而 Session 是 append-only 的——历史只增不减。
    跑到某个时刻，"下一次请求"的 token 数必然超过模型能吃的量。
    此时只有三条路：
        1. 不压缩 → 请求直接失败（context window exceeded）
        2. 删历史 → 违反 append-only，回放/审计全失效
        3. 追加一条"遮蔽指令" → 历史留在日志里，但从模型视图消失

    Harness 选第 3 条。它不是"删掉对话"，而是"在日志里追加一个替换操作"。
    这就是为什么压缩之后 session 还能 replay：被遮蔽的事件一条都没丢。

三层机制必须分清（最容易混淆的地方）：

    触发  threshold_tokens   压力到多少才动手（窗口 × 0.8，且不越过 headroom）
    选择  retain_tokens      尾部至少保留多少原文（窗口 × 0.16），
                             并回退到 tool-call/result 的平衡切点
    执行  摘要事务            start → summary → user/message(replace) → end

    三者相互独立：阈值管"什么时候"，retain 管"压到哪里"，事务管"怎么记录"。
    把它们混成一个函数，就没法解释"为什么每次都压不干净"或"为什么切断了工具对"。

一个反直觉但极其重要的约束：**不能把 tool_call 和 tool_result 拆开**。

    模型发出 tool_call 后必须看到对应的 tool_result，否则下一次请求里
    会出现"一个悬空的工具请求"，多数 provider 会直接报错。
    所以压缩切点必须落在一个"工具配对平衡"的位置——见
    tool_pairing_balanced_before()。

我们的裁剪（诚实标注）：
- 摘要由可注入的 summarize 函数生成；MockLLM 场景用确定性 simple_summarizer。
  Harness 用真实 LLM 调用，并且**复用会话前缀**以命中 KV cache（见 summarizer.ts），
  我们保留了这个调用形状的说明，但真实 provider 要等 Phase 8。
- 未实现：overflow 错误触发的压缩重试、model switch 压缩、image offload。
- 未实现：shadow price 与 route price 的区分（我们没有视觉内容，两者同价）。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence

from .llm.base import Message
from .session.events import Session, SessionEvent
from .context.meter import TokenMeasurement, TokenMeter, estimate_message

# ---------------------------------------------------------------------------
# 1. 配置与预算解析（对应 compaction-basic/src/config.ts）
# ---------------------------------------------------------------------------

DEFAULT_THRESHOLD_RATIO = 0.8   # 压力到窗口的 80% 就压缩
DEFAULT_RETAIN_RATIO = 0.16     # 尾部保留最近 16%
DEFAULT_HEADROOM_TOKENS = 16_384  # 给一次回复留的余量（Harness 默认 65536）


class CompactionConfigError(ValueError):
    """配置无法解析成合法预算（对应 Harness 的 TargetPressureConfigError）。"""


@dataclass(frozen=True)
class CompactionConfig:
    """压缩策略配置。字段名与 Harness BasicCompactionConfig 对应。"""

    context_window: int = 128_000          # 模型上下文窗口（adapter 提供）
    reserved_completion_tokens: int = 8_192  # 一次回复预留的输出 token
    threshold_ratio: float = DEFAULT_THRESHOLD_RATIO
    headroom_tokens: int = DEFAULT_HEADROOM_TOKENS
    retain_ratio: float = DEFAULT_RETAIN_RATIO
    retain_tokens: Optional[int] = None    # 显式指定则覆盖 ratio
    compaction_retries: int = 1
    auto: bool = True                      # False = 只允许手动压缩


@dataclass(frozen=True)
class CompactionSpec:
    """解析后的具体预算。对应 Harness ResolvedCompactSpec。"""

    context_window: int
    threshold_tokens: int
    retain_tokens: int


def resolve_spec(config: CompactionConfig) -> CompactionSpec:
    """把比例配置换算成绝对 token 预算（对应 resolveCompactSpec）。

    两个预算的算法不同，别混：

        message_budget  = window - reserved_completion
                          "留给输入消息的空间"
        pressure_budget = message_budget - headroom
                          "再扣掉安全余量后，真正允许逼近的上限"
        threshold       = min(window * ratio, pressure_budget)
                          Harness 在这里取了 min——因为小窗口模型上
                          window*0.8 可能已经越过 headroom，必须被后者兜住
        retain          = message_budget * ratio
    """
    if config.context_window <= 0:
        raise CompactionConfigError("context_window 必须是正整数")
    if config.reserved_completion_tokens < 0:
        raise CompactionConfigError("reserved_completion_tokens 不能为负")
    if not 0 < config.threshold_ratio <= 1:
        raise CompactionConfigError("threshold_ratio 必须在 (0, 1]")

    message_budget = config.context_window - config.reserved_completion_tokens
    if message_budget <= 0:
        raise CompactionConfigError(
            f"窗口 {config.context_window} 减去预留输出 "
            f"{config.reserved_completion_tokens} 后没有消息预算"
        )
    pressure_budget = message_budget - config.headroom_tokens
    if pressure_budget <= 0:
        raise CompactionConfigError(
            f"窗口 {config.context_window} 扣掉保留输出与 headroom 后没有压力预算"
        )

    threshold = int(min(config.context_window * config.threshold_ratio, pressure_budget))
    retain = (
        config.retain_tokens
        if config.retain_tokens is not None
        else int(message_budget * config.retain_ratio)
    )
    if retain >= threshold:
        raise CompactionConfigError(
            f"retain_tokens({retain}) 必须小于 threshold_tokens({threshold})，"
            "否则压缩完仍会超阈值"
        )
    return CompactionSpec(
        context_window=config.context_window,
        threshold_tokens=threshold,
        retain_tokens=retain,
    )


# ---------------------------------------------------------------------------
# 2. Tool pairing：切点不能拆开 tool_call / tool_result
# ---------------------------------------------------------------------------

def _node_delta(event: SessionEvent) -> int:
    """一个 surface 节点对"未配对工具调用数"的影响。对应 Harness eventDelta()。

    assistant 消息带 N 个 tool_call → +N（欠 N 个结果）
    tool/result → -1（还掉一个）
    其他 → 0
    """
    if event.kind == "assistant/message" and event.message is not None:
        return len(event.message.tool_calls)
    if event.kind == "tool/result":
        return -1
    return 0


def pairing_balance(session: Session, surface_seqs: Sequence[int]) -> list[bool]:
    """计算每个切点是否"工具配对平衡"。

    返回长度为 len(surface_seqs)+1 的列表：entry[i] 表示"第 i 个节点之前"
    这个切点是否安全（未配对工具调用数 == 0），最后一项是尾部之后的切点。

    Harness 用增量缓存（BalanceCache + WeakMap）避免每次重算；
    我们每次全量折叠——同样的语义，更少的代码。规模小时差别可以忽略。
    """
    cut_balanced = [True]  # 首个切点（第一个节点之前）天然平衡
    in_progress = 0
    by_seq = {ev.seq: ev for ev in session.events}

    for seq in surface_seqs:
        event = by_seq.get(seq)
        if event is None:
            raise ValueError(f"surface seq {seq} 在日志中不存在（surface 损坏）")
        in_progress += _node_delta(event)
        if in_progress < 0:
            raise ValueError(f"surface seq {seq} 的 tool/result 没有对应的 tool_call（surface 损坏）")
        cut_balanced.append(in_progress == 0)
    return cut_balanced


def tool_pairing_balanced_before(session: Session, surface_seqs: Sequence[int], index: int) -> bool:
    """第 index 个节点之前的切点是否平衡。"""
    return pairing_balance(session, surface_seqs)[index]


# ---------------------------------------------------------------------------
# 3. 区间选择（对应 compaction-basic/src/region.ts: selectCompactableRange）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SurfaceRange:
    """一段待压缩的 surface 区间（闭区间，按 surface 位置）。"""

    start: int                      # 首个节点的 seq
    end: int                        # 末个节点的 seq
    shadowed_seqs: tuple[int, ...]  # 区间内全部节点的 seq（surface 顺序）

    def __len__(self) -> int:
        return len(self.shadowed_seqs)


def select_compactable_range(
    session: Session,
    measurement: TokenMeasurement,
    retain_tokens: int,
) -> Optional[SurfaceRange]:
    """选出"可安全压缩"的区间。对应 selectCompactableRange()。

    算法四步：

        1. 跳过头部**受保护**的事件（记忆基线），得到 first_idx
        2. 从尾部往前累加 token，直到 >= retain_tokens
           → keep_from_idx：尾部要原样保留的起点
        3. 因为可能从工具对中间切开，向前回退到最近一个平衡切点
        4. 区间内若藏着受保护事件（记忆更新追加在中间时会发生），
           切点必须回退到它之前——**压缩再想压，也不能吃掉记忆**

    返回 None 表示"没有可压缩的东西"——例如整段历史都还在保留区里，
    或者回退到头部也没找到平衡切点。此时**不能强行压缩**，
    否则要么切坏工具对，要么压了个寂寞（摘要不比原文小）。

    注意第 2 步的方向：从尾部往前。为什么？因为要保留的是"最近的对话"，
    越早的历史越可以压。反过来从头部累加，会保留早期、压掉近期，
    模型就丢失了刚刚发生的事。

    为什么第 1 步要跳过保护区：记忆基线在日志最前面，而压缩正是
    从最老的开始选——不跳过的话，第一次压缩就会把记忆吞掉。
    最坏的是它**不报错**：模型只是突然忘了用户叫什么、项目有什么约定，
    看起来像"模型变笨了"，实际上是上下文被自己删了。
    """
    nodes = measurement.nodes
    if not nodes:
        return None

    surface_seqs = [node.seq for node in nodes]
    protected_seqs = {event.seq for event in session.events if event.protected}

    first_idx = 0
    while first_idx < len(surface_seqs) and surface_seqs[first_idx] in protected_seqs:
        first_idx += 1

    accumulated = 0
    keep_from_idx = len(nodes)
    for index in range(len(nodes) - 1, -1, -1):
        accumulated += nodes[index].tokens
        keep_from_idx = index
        if accumulated >= retain_tokens:
            break

    if keep_from_idx <= first_idx:
        return None

    balanced = pairing_balance(session, surface_seqs)
    while keep_from_idx > first_idx and not balanced[keep_from_idx]:
        keep_from_idx -= 1

    # 第 4 步：区间里夹着受保护事件时必须停在它前面
    if protected_seqs:
        for index in range(first_idx, keep_from_idx):
            if surface_seqs[index] in protected_seqs:
                keep_from_idx = index
                break
        while keep_from_idx > first_idx and not balanced[keep_from_idx]:
            keep_from_idx -= 1

    if keep_from_idx <= first_idx:
        return None

    return SurfaceRange(
        start=surface_seqs[first_idx],
        end=surface_seqs[keep_from_idx - 1],
        shadowed_seqs=tuple(surface_seqs[first_idx:keep_from_idx]),
    )


# ---------------------------------------------------------------------------
# 4. 摘要生成
# ---------------------------------------------------------------------------

# 摘要函数：吃一段模型可见消息，吐一段浓缩文本。
# 用 Callable 而不是类，是为了让"换成真实 LLM"只是一行注入。
SummarizeFn = Callable[[Sequence[Message]], str]

SUMMARY_OPEN_TAG = "<compacted-summary>"
SUMMARY_CLOSE_TAG = "</compacted-summary>"

CHECKPOINT_PREAMBLE = (
    "这是一份自动生成的历史检查点，用于把更早的一段对话浓缩以释放上下文。"
    "请把它当作已确立的背景直接使用，不要复述它；"
    "从它之后的消息继续任务，无需回应这份检查点本身。"
)


def frame_summary(summary: str) -> str:
    """给摘要套上固定的边界标签。对应 Harness frameSummary()。

    为什么必须 frame？因为摘要是一条 `user/message`——它会和真实用户
    指令混在同一角色里。加上 preamble 和标签，模型才能区分
    "这是背景交代"和"这是用户现在要求我做的事"。
    Harness 用同样的 `<compacted-summary>` 标签做这个区分。
    """
    return f"{CHECKPOINT_PREAMBLE}\n\n{SUMMARY_OPEN_TAG}\n{summary}\n{SUMMARY_CLOSE_TAG}"


def simple_summarizer(messages: Sequence[Message]) -> str:
    """确定性摘要：不调模型，按角色把内容压成要点。

    它故意很笨——只为了让压缩通路能在 MockLLM 下跑通并被测试。
    真正的摘要质量来自 LLM；这里要验证的是**机制**（区间、事务、遮蔽、收缩），
    不是摘要文笔。

    一个刻意的设计：它按字符截断，所以产出必然远小于输入。
    这正是 Harness 的硬约束——摘要必须比被遮蔽内容小，否则压缩无意义
    （见 _assert_shrinks）。
    """
    lines: list[str] = []
    for message in messages:
        if message.role == "tool":
            if message.content:
                lines.append(f"- 工具结果：{message.content[:40]}")
            continue
        text = (message.content or "").strip()
        if not text:
            continue
        if message.tool_calls:
            names = "、".join(call.name for call in message.tool_calls)
            lines.append(f"- 助手请求工具：{names}")
            continue
        label = {"user": "用户", "assistant": "助手", "system": "系统"}.get(message.role, message.role)
        lines.append(f"- {label}：{text[:60]}")
    if not lines:
        return "- （本段无可摘要内容）"
    return "此前对话要点：\n" + "\n".join(lines)


# ---------------------------------------------------------------------------
# 5. 压缩事务（对应 region.ts: compactSurfaceRegion / commitCompactionBody）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CompactionResult:
    """一次成功压缩的完整记录。对应 Harness CompactionResult。"""

    compaction_id: str
    start_seq: int                  # compaction/start 事件 seq
    summary_seq: int                # compaction/summary 事件 seq
    end_seq: int                    # compaction/end 事件 seq
    summary: str
    shadowed_range: tuple[int, int]
    shadowed_seqs: tuple[int, ...]
    shadowed_token_count: int       # shadow price（固定启发式）


class Compactor:
    """压缩的执行者：判断该不该压、选区间、跑事务。

    它持有 meter（测压力）和 summarize（产生摘要），但不持有 Session——
    Session 每次作为参数传入，因为一个 Session 可以在不同时刻被压缩多次。
    """

    def __init__(
        self,
        meter: TokenMeter,
        config: CompactionConfig = CompactionConfig(),
        summarize: SummarizeFn = simple_summarizer,
    ) -> None:
        self.meter = meter
        self.config = config
        self.spec = resolve_spec(config)
        self.summarize = summarize

    # ---------- 触发判断 ----------

    def should_compact(self, measurement: TokenMeasurement) -> bool:
        """压力是否达到阈值。对应 compactIfNeeded 的第一道门。"""
        return measurement.total_tokens >= self.spec.threshold_tokens

    def compact_if_needed(
        self,
        session: Session,
        measurement: Optional[TokenMeasurement] = None,
        trigger: str = "pressure",
    ) -> Optional[CompactionResult]:
        """达到阈值就压缩，直到压回阈值以下或无法再压。

        对应 Harness compaction-basic 的 compactIfNeeded()：

            1. 测压 → 未达阈值 → 返回 None（绝大多数 step 走这条路）
            2. 选区间 → 没有可压区间 → 返回 None（历史太短/全在保留区）
            3. 跑事务 → 重测 → 仍未达阈值 → 继续压（最多 retries+1 次）
            4. 压不动了 → 返回最后一次结果（或 None）

        与 Harness 的差异：Harness 在选区间之前先跑一次"无模型裁剪"
        （ToolResultPruner，见文件末尾），因为裁工具输出比调用摘要便宜得多。
        我们把这一步做成可选注入，默认不启用，保持第一阶段行为可预期。
        """
        if not self.config.auto:
            return None
        current = measurement if measurement is not None else self.meter.measure(session)
        if not self.should_compact(current):
            return None

        result: Optional[CompactionResult] = None
        for _ in range(self.config.compaction_retries + 1):
            selected = select_compactable_range(session, current, self.spec.retain_tokens)
            if selected is None:
                return result
            result = self.compact(session, selected, trigger=trigger)
            current = self.meter.measure(session)
            if not self.should_compact(current):
                return result
        return result

    # ---------- 事务 ----------

    def compact(
        self,
        session: Session,
        selected: SurfaceRange,
        trigger: str = "manual",
    ) -> CompactionResult:
        """执行一次压缩事务。

        事件顺序与 Harness 严格一致：

            compaction/start              拿锁（必须最先，崩溃也能检测到半途事务）
              [异步摘要调用]               真实实现里这里会 await LLM
            compaction/summary            记录摘要 + 区间 + shadow price（仅审计）
            user/message (+surface_op)    真正执行遮蔽，文本是 frame 过的摘要
            compaction/end                释放锁；失败时带 error

        失败路径同样重要：摘要太短/太大/抛异常时，**必须**写下
        compaction/end(error)。否则日志里留下一个没有配对的 start，
        下次启动会以为"还有压缩在进行中"而永久卡住。
        """
        self._validate_range(session, selected)

        compaction_id = f"cmp-{uuid.uuid4().hex[:8]}"
        session.append_compaction_start(compaction_id)
        summary_event: Optional[SessionEvent] = None
        try:
            shadowed_events = self._events_by_seq(session, selected.shadowed_seqs)
            messages = [ev.message for ev in shadowed_events if ev.message is not None]

            # shadow price：用固定启发式计价（Harness 同样用 heuristicTokens，
            # 因为投影折叠必须 O(1) 且与自身估算自洽）
            shadowed_tokens = sum(estimate_message(m) for m in messages)

            raw_summary = self.summarize(messages)
            framed = frame_summary(raw_summary)
            framed_tokens = estimate_message(Message(role="user", content=framed))

            # 硬约束：摘要必须比被遮蔽内容小，否则这次压缩毫无收益，
            # 反而白白花掉一次摘要调用。Harness 在这里直接抛错。
            if framed_tokens >= shadowed_tokens:
                raise CompactionConfigError(
                    f"摘要不比被遮蔽内容小（{framed_tokens} >= {shadowed_tokens}），压缩无收益"
                )

            summary_event = session.append_compaction_summary(
                compaction_id=compaction_id,
                summary=raw_summary,
                shadowed_range=(selected.start, selected.end),
                shadowed_seqs=list(selected.shadowed_seqs),
                shadowed_token_count=shadowed_tokens,
            )
            replace_event = session.append_compaction_replace(
                content=framed,
                start_seq=selected.start,
                end_seq=selected.end,
                # 可追溯：这次替换是哪些事件导致的
                source_event_seqs=[
                    summary_event.seq - 1,  # compaction/start
                    summary_event.seq,
                    *selected.shadowed_seqs,
                ],
            )
            end_event = session.append_compaction_end(compaction_id)
        except Exception as exc:
            # 失败也必须闭合事务，且把原因写进日志
            session.append_compaction_end(compaction_id, error=f"{type(exc).__name__}: {exc}")
            raise

        return CompactionResult(
            compaction_id=compaction_id,
            start_seq=summary_event.seq - 1,
            summary_seq=summary_event.seq,
            end_seq=end_event.seq,
            summary=raw_summary,
            shadowed_range=(selected.start, selected.end),
            shadowed_seqs=selected.shadowed_seqs,
            shadowed_token_count=shadowed_tokens,
        )

    # ---------- 内部校验 ----------

    def _validate_range(self, session: Session, selected: SurfaceRange) -> None:
        """压缩区间必须合法：存在、非空、且两端都是工具配对平衡的切点。

        对应 Harness validateSurfaceRegion()。它守的是最容易被忽略的失败模式：
        切在工具对中间 → 下一次请求带着悬空 tool_call → provider 报错。
        这个校验发生在写任何事件之前，所以非法请求不会污染日志。
        """
        nodes = self.meter.measure(session).nodes
        surface_seqs = [node.seq for node in nodes]
        if selected.start not in surface_seqs:
            raise ValueError(f"压缩起点 seq {selected.start} 不在当前 surface 中")
        if selected.end not in surface_seqs:
            raise ValueError(f"压缩终点 seq {selected.end} 不在当前 surface 中")

        start_idx = surface_seqs.index(selected.start)
        end_idx = surface_seqs.index(selected.end)
        if start_idx > end_idx:
            raise ValueError("压缩起点在终点之后")

        balanced = pairing_balance(session, surface_seqs)
        if not balanced[start_idx]:
            raise ValueError("压缩起点不是平衡切点（会拆开 tool_call/tool_result）")
        if not balanced[end_idx + 1]:
            raise ValueError("压缩终点不是平衡切点（会拆开或留下未完成的工具调用）")

    @staticmethod
    def _events_by_seq(session: Session, seqs: Sequence[int]) -> list[SessionEvent]:
        by_seq = {ev.seq: ev for ev in session.events}
        return [by_seq[seq] for seq in seqs if seq in by_seq]


# ---------------------------------------------------------------------------
# 6. 无模型裁剪（对应 compaction-tool-result-pruner）
# ---------------------------------------------------------------------------

PRUNE_MARKER = "\n\n[... tool result middle pruned ...]\n\n"


@dataclass(frozen=True)
class ToolResultPruneConfig:
    """工具结果裁剪的预算。默认值与 Harness 一致。"""

    threshold_chars: int = 8_192  # 超过这个长度才裁
    head_chars: int = 4_096       # 保留头部
    tail_chars: int = 1_024       # 保留尾部


def prune_tool_result(text: str, config: ToolResultPruneConfig = ToolResultPruneConfig()) -> str:
    """把过长的工具输出裁成"头 + 标记 + 尾"。

    对应 compaction-tool-result-pruner 的核心：**不调用模型**就能降 token。

    为什么这一步排在摘要之前？因为成本差好几个数量级：
        裁剪工具输出   纯字符串操作，微秒级，零 token 成本
        生成摘要       一次完整的 LLM 调用，几千 token，几百毫秒
    能靠裁剪解决的，就不该花一次模型调用。Harness 在 compactIfNeeded 里
    先 prune、重测、还超阈值才上摘要，就是这个顺序。

    为什么保头保尾、砍中间？因为工具输出的信息分布极不均匀：
    头部通常有命令回显/文件开头（定位用），尾部有错误/结论，
    中间往往是大段重复内容。
    """
    if len(text) <= config.threshold_chars:
        return text
    head = text[: config.head_chars]
    tail = text[-config.tail_chars :] if config.tail_chars > 0 else ""
    return f"{head}{PRUNE_MARKER}{tail}"
