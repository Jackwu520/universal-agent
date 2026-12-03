"""TokenMeter：上下文压力计量（估算 + provider 锚点 + 增量重定价）。

对应 DeepSeek Harness packages/llm/token-meter：
- estimate.ts                固定密度启发式（CHARS_PER_TOKEN=4 等）
- surface-fold.ts            plan/commit 的逐节点定价，replace 时做有符号增量
- measurement-projection.ts  anchor：最近一次成功调用的 usage 事实
- index.ts measure()         usage 锚点 + 只对锚点之后的增量做估算

为什么不能只用启发式，也不能只用 provider usage？

    纯启发式：会漂。中文、JSON schema 都被系统性低估（Harness 文档明说），
              累计到几万 token 时误差足以让"还剩多少窗口"完全失真。
    纯 usage ：会滞后。usage 是上一次请求的**事后**结果；
              压缩刚发生、历史刚被遮蔽时，下一次请求还没发，
              你手上没有任何新数字，压力显示会停在压缩前的值。

    Harness 的解法是混合：
        baseline = 上一次 provider usage（真实锚点）
        delta    = 当前 surface 相对锚点快照的**有符号**启发式增量
        total    = max(0, baseline + delta)

    于是压缩一发生，surface 总量立刻下降，total 跟着下降——
    不需要等下一次 provider 回报。这就是"锚点 + 增量"的价值。

我们的裁剪（诚实标注）：
- 没有 image/file 内容块，因此 route-pricing 的视觉定价、image offload 投影未实现。
- 没有 system/message 事件（system 由 ContextBuilder 注入），breakdown 的
  system 部分改为对传入的 system_prompt 计价。
- turn-usage（按 turn 聚合用量）需要 turn/step 边界事件，等 turn/step 分离那一阶段再做。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Optional

from ..llm.base import Message, TokenUsage
from ..request import RequestHeader
from ..session.events import Session

# ---- 与 Harness estimate.ts 完全一致的常量 ----
CHARS_PER_TOKEN = 4      # 固定文本密度：4 字符 ≈ 1 token
BLOCK_OVERHEAD = 4       # 每个内容块的 JSON 结构开销
ROLE_OVERHEAD = 4        # 每条消息的角色字段开销


def _ceil_div(value: int, divisor: int = CHARS_PER_TOKEN) -> int:
    return -(-value // divisor)


def estimate_system_message(message: Message) -> int:
    """system 消息计价：纯文本密度 + 角色开销，没有 per-block 开销。

    对应 Harness estimateSystemMessage()：system 被适配器序列化成纯字符串，
    不是类型化内容块，所以不按 block 计价。
    """
    text = message.content.strip()
    if not text:
        return 0
    return _ceil_div(len(text)) + ROLE_OVERHEAD


def estimate_content(message: Message) -> int:
    """消息内容计价：文本块 + 工具调用块，各加结构开销。"""
    tokens = 0
    if message.content:
        # text block
        tokens += _ceil_div(len(message.content)) + BLOCK_OVERHEAD
    for call in message.tool_calls:
        # tool-call block：名字 + 参数 JSON 分别计价
        arguments = json.dumps(call.arguments, sort_keys=True, ensure_ascii=False)
        tokens += _ceil_div(len(call.name)) + _ceil_div(len(arguments)) + BLOCK_OVERHEAD
    return tokens


def estimate_message(message: Message) -> int:
    """一条模型可见消息的启发式价格。"""
    if message.role == "system":
        return estimate_system_message(message)
    return estimate_content(message) + ROLE_OVERHEAD


def estimate_tools_tokens(header: Optional[RequestHeader]) -> int:
    """工具 schema 计价（请求信封里唯一被计价的字段）。"""
    if header is None or len(header.tools) == 0:
        return 0
    payload = json.dumps(list(header.tools), sort_keys=True, ensure_ascii=False)
    return _ceil_div(len(payload)) + BLOCK_OVERHEAD


@dataclass(frozen=True)
class MeterNode:
    """一个被定价的 surface 节点：seq + 启发式 token 数。"""

    seq: int
    tokens: int


@dataclass(frozen=True)
class TokenMeasurement:
    """一次测量结果。对应 Harness TokenMeasurement（裁掉 route 相关字段）。

    nodes 是"当前 surface 的逐节点定价"，对应 Harness measurement.nodes。
    压缩的区间选择**必须**用它：只知道总量无法决定"保留尾部多少 token"，
    也不知道每一条消息单独多贵。
    """

    baseline_kind: str          # none | estimated | usage
    baseline_tokens: int        # 锚点
    surface_delta_tokens: int   # 相对锚点的有符号增量（压缩后为负）
    total_tokens: int           # max(0, baseline + delta) —— 下一次请求的压力
    surface_tokens: int         # 当前可见 surface 的启发式总价
    nodes: tuple[MeterNode, ...] = ()  # 逐节点定价（surface 顺序）

    @property
    def baseline_is_provider(self) -> bool:
        return self.baseline_kind == "usage"


@dataclass(frozen=True)
class TokenBreakdown:
    """上下文构成（不是成本）。对应 Harness ContextBreakdownProjection。

    三项都用同一套启发式，所以它们不会等于 provider 锚定的 total——
    这正是为什么 total 要锚在 usage 上，而不是把三项加起来。
    """

    system_tokens: int
    tools_tokens: int
    message_tokens: int


class TokenMeter:
    """按日志增量折叠的计量器。一个 meter 服务一个 Session。"""

    def __init__(self) -> None:
        self._consumed: int = 0
        self._nodes: list[MeterNode] = []
        self._header: Optional[RequestHeader] = None

        # 锚点：最近一次 assistant/message 时的快照（Harness measurement.anchor）
        self._anchor_nodes: Optional[tuple[MeterNode, ...]] = None
        self._anchor_header: Optional[RequestHeader] = None
        self._anchor_assistant_tokens: int = 0
        self._anchor_usage: Optional[TokenUsage] = None

    # ---------- 折叠 ----------

    def _sync(self, session: Session) -> None:
        events = session.events
        for ev in events[self._consumed :]:
            self._fold_event(ev)
        self._consumed = len(events)

    def _fold_event(self, ev) -> None:
        if ev.kind == "request/header" and ev.payload is not None:
            self._header = ev.payload["header"]
            return
        if ev.message is None:
            return

        tokens = estimate_message(ev.message)

        # 锚点在"提交 assistant 节点之前"建立：锚点表面 + assistant 自身价格
        # （Harness _foldEvent 里先 snapshot 再 commit）
        if ev.kind == "assistant/message" and ev.surface_op is None:
            self._anchor_nodes = tuple(self._nodes)
            self._anchor_header = self._header
            self._anchor_assistant_tokens = tokens
            self._anchor_usage = (ev.payload or {}).get("usage")

        # 放置节点：replace 时删除区间节点、在区间起点插入替代节点
        if ev.surface_op is not None:
            start, end = ev.surface_op.start_seq, ev.surface_op.end_seq
            insert_at = len(self._nodes)
            kept: list[MeterNode] = []
            for node in self._nodes:
                if start <= node.seq <= end:
                    insert_at = min(insert_at, len(kept))
                    continue
                kept.append(node)
            kept.insert(insert_at, MeterNode(seq=ev.seq, tokens=tokens))
            self._nodes = kept
        else:
            self._nodes.append(MeterNode(seq=ev.seq, tokens=tokens))

    # ---------- 测量 ----------

    def measure(self, session: Session, request_header: Optional[RequestHeader] = None) -> TokenMeasurement:
        """算出"下一次请求"的压力。对应 Harness TokenMeter.measure()。"""
        self._sync(session)
        header = request_header if request_header is not None else self._header
        surface_tokens = sum(node.tokens for node in self._nodes)

        anchor_available = (
            self._anchor_nodes is not None
            and _headers_equal(self._anchor_header, header)
        )
        if not anchor_available:
            # 没有可信锚点：整份上下文按启发式计价，delta 记 0
            baseline_tokens = estimate_tools_tokens(header) + surface_tokens
            return TokenMeasurement(
                baseline_kind="estimated" if baseline_tokens > 0 else "none",
                baseline_tokens=baseline_tokens,
                surface_delta_tokens=0,
                total_tokens=baseline_tokens,
                surface_tokens=surface_tokens,
                nodes=tuple(self._nodes),
            )

        assert self._anchor_nodes is not None
        anchor_surface = sum(node.tokens for node in self._anchor_nodes) + self._anchor_assistant_tokens
        estimated_anchor = estimate_tools_tokens(header) + anchor_surface

        # 只有当 provider usage 不小于"完整启发式价格"时才拿它当锚点。
        # 否则（估算比真实还大）用估算，否则增量可能把总量算成负数逻辑。
        usage = self._anchor_usage
        if usage is not None and usage.total() >= estimated_anchor:
            baseline_kind, baseline_tokens = "usage", usage.total()
        else:
            baseline_kind, baseline_tokens = "estimated", estimated_anchor

        delta = surface_tokens - anchor_surface
        return TokenMeasurement(
            baseline_kind=baseline_kind,
            baseline_tokens=baseline_tokens,
            surface_delta_tokens=delta,
            total_tokens=max(0, baseline_tokens + delta),
            surface_tokens=surface_tokens,
            nodes=tuple(self._nodes),
        )

    def breakdown(self, session: Session, system_prompt: str = "") -> TokenBreakdown:
        """上下文构成：system / tools / 其余消息。"""
        self._sync(session)
        system_tokens = estimate_system_message(Message(role="system", content=system_prompt))
        tools_tokens = estimate_tools_tokens(self._header)
        message_tokens = sum(node.tokens for node in self._nodes)
        return TokenBreakdown(
            system_tokens=system_tokens,
            tools_tokens=tools_tokens,
            message_tokens=message_tokens,
        )


def _headers_equal(a: Optional[RequestHeader], b: Optional[RequestHeader]) -> bool:
    """None 只与 None 相等；否则逐字段比较（复用 request.header_equals）。"""
    from ..request import header_equals

    if a is None or b is None:
        return a is b
    return header_equals(a, b)
