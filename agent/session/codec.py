"""事件编解码：SessionEvent ⇄ 可 JSON 序列化的 dict。

对应 DeepSeek Harness 的 `session-persistence/src/storage-contract.ts`：
写入前必须证明"这个值可以无损地变成 JSON"，读回时按同一套规则还原。

为什么要把编解码集中在一个文件里？

    持久化最常见的 bug 不是"写不进去"，而是**写读不对称**：
    写的时候把 tuple 变成了 list，读的时候忘了转回来；
    写的时候 `arguments` 是 dict，读的时候变成了 str。
    这类错误不会在写入时暴露——日志看起来完全正常，
    直到某天 `compaction` 拿着 list 去当区间切，才炸在一个毫不相干的地方。

    所以规则是：**编码与解码必须写在相邻的两行里，且只有这一处**。
    任何模块都不许自己 json.dumps 一条事件。

为什么用 `$t` 类型标签，而不是给每种 payload 写一个专用函数？

    payload 是混合结构：`assistant/message` 里放 TokenUsage，
    `request/header` 里放 RequestHeader，`compaction/summary` 里放 tuple。
    逐 kind 手写编解码意味着"加一个字段要改两处"，漏掉一处的后果是
    那个字段静默消失（JSON 里少一个 key，读取方拿到 None，不报错）。

    代价是日志里多出一点标签噪音。但换来的是：**新增 payload 类型时，
    只需在 `_encode_value` / `_decode_value` 各加一个分支**，
    而所有已有事件自动获得往返能力。

未知事件类型：fail-closed，但原样透传

    Harness 的规则是：不认识的事件类型，除非写入方标了 `ignorable: true`，
    否则**拒绝解释整个日志**。理由一句话——老代码"猜"新事件，
    可能重建出一个看起来正常、实际错误的会话；而打不开只是不方便。

    标了 ignorable 的我们不丢弃，而是保留成一条 raw 事件（payload 里存原始行），
    并且**写回时原样输出**。丢弃会让 seq 断号（seq 是 replace 区间的地址），
    而 seq 断号 = 遮蔽区间整体错位 = 静默吞掉对话。
"""

from __future__ import annotations

import json
from typing import Any

from ..llm.base import Message, TokenUsage, ToolCall
from ..request import CallConfig, RequestContext, RequestHeader
from .events import ReplaceOp, SessionEvent
from ..turn import TurnEnd

# 类型标签的键名。payload 的键都是 snake_case 语义名，不会撞上。
TAG = "$t"

# 本 build 认识的所有事件类型。不在其中的一律走 fail-closed 分支。
KNOWN_EVENT_KINDS = frozenset(
    {
        "user/message",
        "assistant/message",
        "tool/call",
        "tool/result",
        "memory/baseline",
        "memory/update",
        "compaction/start",
        "compaction/summary",
        "compaction/end",
        "request/header",
        "request/context",
        "turn/start",
        "turn/end",
        "step/start",
        "step/end",
    }
)


class CodecError(Exception):
    """编解码失败（结构性损坏，不是"文件末尾被截断"）。"""


class UnsupportedEventError(CodecError):
    """日志里有本 build 不认识、且没标 ignorable 的事件类型。

    这不是"文件坏了"，而是"写它的版本比读它的新"。
    拒绝解释比猜一个结果安全：猜错会得到一个看似正常、实际错误的会话。
    """


# ---------- 单值编解码（payload 内部递归） ----------


def _encode_value(value: Any) -> Any:
    """把 payload 里的类型化对象转成 JSON 友好的结构。

    递归进入 dict / list，所以 payload 嵌套多深都能处理。
    """
    if isinstance(value, TokenUsage):
        return {
            TAG: "usage",
            "input_tokens": value.input_tokens,
            "output_tokens": value.output_tokens,
            "cache_read_tokens": value.cache_read_tokens,
            "cache_write_tokens": value.cache_write_tokens,
            "reasoning_tokens": value.reasoning_tokens,
        }
    if isinstance(value, ToolCall):
        return {TAG: "tool_call", **_encode_tool_call(value)}
    if isinstance(value, CallConfig):
        return {
            TAG: "call_config",
            "provider": value.provider,
            "model": value.model,
            "temperature": value.temperature,
            "max_tokens": value.max_tokens,
        }
    if isinstance(value, RequestHeader):
        # tools 是 tuple[dict]，dict 里可能有嵌套，所以整体过一遍 _encode_value
        return {
            TAG: "header",
            "config": _encode_value(value.config),
            "tools": [_encode_value(t) for t in value.tools],
        }
    if isinstance(value, RequestContext):
        return {
            TAG: "context",
            "provider": value.provider,
            "model": value.model,
            "context_window": value.context_window,
            "system_prompt_hash": value.system_prompt_hash,
        }
    if isinstance(value, TurnEnd):
        return {TAG: "turn_end", "value": value.to_payload()}
    if isinstance(value, tuple):
        return {TAG: "tuple", "items": [_encode_value(v) for v in value]}
    if isinstance(value, dict):
        return {str(k): _encode_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_encode_value(v) for v in value]
    return value


def _decode_value(value: Any) -> Any:
    """`_encode_value` 的逆运算。两个函数必须成对修改。"""
    if not isinstance(value, dict):
        if isinstance(value, list):
            return [_decode_value(v) for v in value]
        return value

    tag = value.get(TAG)
    if tag is None:
        return {str(k): _decode_value(v) for k, v in value.items()}

    if tag == "usage":
        return TokenUsage(
            input_tokens=int(value.get("input_tokens", 0)),
            output_tokens=int(value.get("output_tokens", 0)),
            cache_read_tokens=int(value.get("cache_read_tokens", 0)),
            cache_write_tokens=int(value.get("cache_write_tokens", 0)),
            reasoning_tokens=int(value.get("reasoning_tokens", 0)),
        )
    if tag == "tool_call":
        return _decode_tool_call(value)
    if tag == "call_config":
        return CallConfig(
            provider=str(value.get("provider", "mock")),
            model=str(value.get("model", "mock-1")),
            temperature=value.get("temperature"),
            max_tokens=value.get("max_tokens"),
        )
    if tag == "header":
        return RequestHeader(
            config=_decode_value(value["config"]),
            tools=tuple(_decode_value(t) for t in value.get("tools", [])),
        )
    if tag == "context":
        return RequestContext(
            provider=str(value.get("provider", "")),
            model=str(value.get("model", "")),
            context_window=value.get("context_window"),
            system_prompt_hash=str(value.get("system_prompt_hash", "")),
        )
    if tag == "turn_end":
        return TurnEnd.from_payload(value["value"])
    if tag == "tuple":
        return tuple(_decode_value(v) for v in value.get("items", []))

    # 未来的标签：不认识就保留原始结构，不猜。
    return {str(k): _decode_value(v) for k, v in value.items()}


# ---------- 消息 / 工具调用 ----------


def _encode_tool_call(call: ToolCall) -> dict[str, Any]:
    out: dict[str, Any] = {"id": call.id, "name": call.name, "arguments": call.arguments}
    # 只有真出错时才写：正常调用带一个 null 字段，会让日志读起来像是"有错误但为空"。
    if call.arguments_error is not None:
        out["arguments_error"] = call.arguments_error
    return out


def _decode_tool_call(d: dict[str, Any]) -> ToolCall:
    return ToolCall(
        id=str(d["id"]),
        name=str(d["name"]),
        arguments=dict(d.get("arguments") or {}),
        arguments_error=d.get("arguments_error"),
    )


def _encode_message(message: Message) -> dict[str, Any]:
    out: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        out["tool_calls"] = [_encode_tool_call(c) for c in message.tool_calls]
    if message.tool_call_id is not None:
        out["tool_call_id"] = message.tool_call_id
    return out


def _decode_message(d: dict[str, Any]) -> Message:
    return Message(
        role=str(d["role"]),
        content=str(d.get("content", "")),
        tool_calls=[_decode_tool_call(c) for c in d.get("tool_calls", [])],
        tool_call_id=d.get("tool_call_id"),
    )


# ---------- 事件 ----------


def encode_event(event: SessionEvent) -> dict[str, Any]:
    """一条事件 → 一行 JSON 的内容。

    未知类型（恢复时保留的 raw 事件）原样吐回原始行，
    保证"读进来再写出去"字节不变——这是日志系统该有的性质。
    """
    if event.kind not in KNOWN_EVENT_KINDS:
        raw = (event.payload or {}).get("raw")
        if isinstance(raw, dict):
            return raw
        raise CodecError(f"无法编码未知事件类型：{event.kind!r}（且没有 raw 原件）")

    out: dict[str, Any] = {"seq": event.seq, "kind": event.kind}
    if event.message is not None:
        out["message"] = _encode_message(event.message)
    if event.tool_call is not None:
        out["tool_call"] = _encode_tool_call(event.tool_call)
    if event.surface_op is not None:
        out["surface_op"] = {
            "start_seq": event.surface_op.start_seq,
            "end_seq": event.surface_op.end_seq,
        }
    if event.payload is not None:
        out["payload"] = _encode_value(event.payload)
    # 布尔只在为真时写：false 是默认值，写出来只是噪音。
    if event.protected:
        out["protected"] = True
    if event.supersedes is not None:
        out["supersedes"] = event.supersedes
    return out


def decode_event(d: dict[str, Any]) -> SessionEvent:
    """一行 JSON 的内容 → 一条事件。

    seq 由调用方校验连续性（见 persistence 的 `_assert_contiguous`），
    这里只做结构还原——两件事分开，是因为"这一行格式对不对"和
    "这段日志能不能用"是两个不同层次的判断。
    """
    if not isinstance(d, dict) or "seq" not in d or "kind" not in d:
        raise CodecError(f"事件行缺少 seq/kind：{d!r:.120}")

    seq = int(d["seq"])
    kind = str(d["kind"])

    if kind not in KNOWN_EVENT_KINDS:
        if d.get("ignorable") is True:
            # 保留原件：不解释、不丢弃、写回时原样输出。
            return SessionEvent(seq=seq, kind=kind, payload={"raw": d})
        raise UnsupportedEventError(
            f"事件 seq={seq} 的类型 {kind!r} 本版本不认识，且未标 ignorable；"
            "拒绝解释整份日志（它可能由更新的版本写入）"
        )

    surface_op = None
    raw_op = d.get("surface_op")
    if isinstance(raw_op, dict):
        surface_op = ReplaceOp(
            start_seq=int(raw_op["start_seq"]), end_seq=int(raw_op["end_seq"])
        )

    payload = d.get("payload")
    return SessionEvent(
        seq=seq,
        kind=kind,
        message=_decode_message(d["message"]) if d.get("message") is not None else None,
        tool_call=_decode_tool_call(d["tool_call"]) if d.get("tool_call") is not None else None,
        surface_op=surface_op,
        payload=_decode_value(payload) if payload is not None else None,
        protected=bool(d.get("protected", False)),
        supersedes=d.get("supersedes"),
    )


def dumps_event(event: SessionEvent) -> str:
    """一行文本（不含换行符）。

    `ensure_ascii=False` 是刻意的：日志要能被人直接读。转义成 \\u4e2d
    虽然合法，但等于把"纯文本可读"这个选型的唯一好处扔掉了。
    `separators` 去掉了逗号后的空格，一条事件少几个字节。
    """
    return json.dumps(encode_event(event), ensure_ascii=False, separators=(",", ":"))


def loads_event(line: str) -> SessionEvent:
    try:
        data = json.loads(line)
    except json.JSONDecodeError as exc:
        raise CodecError(f"事件行不是合法 JSON：{exc}") from exc
    return decode_event(data)
