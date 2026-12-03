"""Request：请求头快照 + 规范化 + 前缀指纹（前缀缓存的地基）。

对应 DeepSeek Harness：
- packages/core/session/src/request-header.ts
      canonicalHeader()     规范化：空工具列表 → 省略字段
      headerEquals()        逐字段比较（工具按顺序比较）
      foldRequestHeader()   从日志离线重建"当前生效的 header"
- packages/core/agent-loop/src/agent.ts 的 buildRequest()
      每次请求前算出 header，与上一次比较，不一样才追加 request/header 事件
      并用 reason 标记：initial / resume / change / series

为什么需要它？

    前缀缓存（KV cache）能命中的前提是：相邻两次请求的**字节前缀完全相同**。
    只要中间任何一处字节变了（system 变了、工具 schema 变了），
    从变化点往后全部失效。所以要有一份"这次请求是在什么配置下构造的"
    的**可重建快照**——不是让你去猜上次发了什么，而是从日志里翻得出来。

    这就是"模型可见即已记录"的延伸：
    不仅消息要能从日志重建，**请求的构造条件**也要能从日志重建。

我们的实现与 Harness 的差异（诚实标注）：
1. Harness 的 server 端 KV cache 是隐式的（请求体里没有 cache_control），
   它靠字节稳定"碰"缓存。我们这里同样不写 cache_control，
   prefix_fingerprint() 只是我们自己加的**诊断工具**，用于肉眼确认前缀稳定。
2. Harness 的 startsSeries 由调用方传入 + surface 变化触发；
   我们简化为：header 变 / system 变 / surface 变，都开新 series。
   不变式相同——series 内前缀可复用，跨 series 不可。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence

from .llm.base import Message, ToolCall


@dataclass(frozen=True)
class CallConfig:
    """一次模型调用的配置。对应 Harness 的 LlmCallConfig。

    provider/model 影响路由与分词；temperature/max_tokens 影响采样。
    这些字段变了一样会让请求字节变化，所以必须进 header。
    """

    provider: str = "mock"
    model: str = "mock-1"
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None


@dataclass(frozen=True)
class RequestHeader:
    """请求头快照。对应 Harness 的 EpochHeader。

    注意：**system prompt 不在 header 里**。
    Harness 源码里 `system?: never` 明确保留了这个字段但禁止使用——
    因为 system 属于消息（system/message 事件），不属于请求配置。
    这个区分很重要：header 描述"怎么调模型"，messages 描述"模型看到什么"。
    """

    config: CallConfig
    tools: tuple[dict[str, Any], ...] = ()  # 空 = 省略字段（与 Harness canonical 一致）


@dataclass(frozen=True)
class RequestContext:
    """请求的路由/上下文元信息。对应 Harness 的 RequestContext。

    我们额外记录 system_prompt_hash：不是 Harness 原字段，而是因为我们
    的 system 由 ContextBuilder 注入在消息头部（Harness 是写进日志的
    system/message）。改 system 会改掉请求字节头部 → 必须开新 series。
    """

    provider: str
    model: str
    context_window: Optional[int] = None
    system_prompt_hash: str = ""


@dataclass(frozen=True)
class SeriesBoundary:
    """一个 request series 的起点，供审计与缓存命中分析。"""

    seq: int
    reason: str  # initial | resume | change | series
    starts_series: bool
    header: RequestHeader


def canonical_header(config: CallConfig, tools: Sequence[dict[str, Any]]) -> RequestHeader:
    """规范化 header。对应 Harness canonicalHeader()。

    规则：工具列表为空时不留空字段（避免 `tools: []` 与 `无 tools`
    被当成两种不同的请求，造成伪"变更"）。
    """
    return RequestHeader(config=config, tools=tuple(tools) if len(tools) > 0 else ())


def header_equals(a: RequestHeader, b: RequestHeader) -> bool:
    """逐字段比较。对应 Harness headerEquals()：工具按**顺序**比较。

    顺序敏感是刻意的：工具 schema 在请求里是按顺序序列化的，
    调换顺序 = 字节变了 = 缓存失效，必须算作不同 header。
    """
    if a.config != b.config:
        return False
    if len(a.tools) != len(b.tools):
        return False
    return all(_canonical_json(x) == _canonical_json(y) for x, y in zip(a.tools, b.tools))


def fold_request_header(
    events: Iterable[Any], from_header: Optional[RequestHeader] = None
) -> Optional[RequestHeader]:
    """从日志折算出"当前生效的 header"。对应 Harness foldRequestHeader()。

    纯函数：不依赖任何运行时状态。这是离线 replay 的基础——
    给你一段日志，你就能知道任意时刻请求是在什么配置下构造的。
    """
    state = from_header
    for ev in events:
        if getattr(ev, "kind", None) == "request/header" and ev.payload is not None:
            state = ev.payload["header"]
    return state


def series_boundaries(events: Iterable[Any]) -> list[SeriesBoundary]:
    """列出所有 series 起点。用于回答"这段会话里缓存被重置过几次、为什么"。"""
    out: list[SeriesBoundary] = []
    for ev in events:
        if getattr(ev, "kind", None) == "request/header" and ev.payload is not None:
            out.append(
                SeriesBoundary(
                    seq=ev.seq,
                    reason=ev.payload.get("reason", "?"),
                    starts_series=bool(ev.payload.get("starts_series")),
                    header=ev.payload["header"],
                )
            )
    return out


# ---------- 以下是我们自己的诊断工具（非 Harness 原机制） ----------


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def message_prefix_keys(messages: Sequence[Message]) -> list[str]:
    """把每条消息序列化成稳定的 key，用于验证"前缀没有变"。

    缓存命中的真实条件是"字节前缀相同"。我们没法在这里抓 wire bytes，
    但可以逐条比较消息的规范化 JSON：只要第 1..k 条 key 完全一致，
    就说明这 k 条消息的字节没有漂移（这也是为什么 append-only 日志重要：
    它保证旧消息永远不会被就地修改）。
    """
    keys: list[str] = []
    for m in messages:
        payload = {
            "role": m.role,
            "content": m.content,
            "tool_call_id": m.tool_call_id,
            "tool_calls": [
                {"id": c.id, "name": c.name, "arguments": c.arguments} for c in m.tool_calls
            ],
        }
        keys.append(_canonical_json(payload))
    return keys


def prefix_fingerprint(messages: Sequence[Message], tools: Sequence[dict[str, Any]]) -> str:
    """整次请求的指纹（前 16 位）。同 series 内应保持"前缀一致、尾部增长"。"""
    payload = {"tools": list(tools), "messages": message_prefix_keys(messages)}
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()[:16]


def shared_prefix_len(a: Sequence[Message], b: Sequence[Message]) -> int:
    """两条消息序列共享多少条完全相同的前缀消息。缓存分析用。"""
    ka, kb = message_prefix_keys(a), message_prefix_keys(b)
    n = 0
    for x, y in zip(ka, kb):
        if x != y:
            break
        n += 1
    return n
