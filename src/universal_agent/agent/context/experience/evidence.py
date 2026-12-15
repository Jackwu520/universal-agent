"""证据引用校验：一条候选经验声称的那句原文，到底在不在它引用的事件里。

## 它解决什么，不解决什么

`origin.py` 已经证明了"这几个 seq 真实存在、类型可当证据、属于这一轮"。它证明不了的
是**这条经验与那几个事件有没有关系**：模型完全可以引用一串真实发生的调用，再写一条
跟它们毫无关系的结论。历史验收里 2/3 的候选与证据不相关，问题就在这里。

这一层补的是**引用真实性**：候选必须逐字摘录一小段原文，而这段原文必须真的出现在它
引用的某个事件里。核不到就整条拒绝，不做"过滤掉坏的留下好的"。

**它证明不了语义正确。** 逐字命中只能说明"这句话确实在那里出现过"，不能说明
"由它推出的结论是对的"——模型可以摘一句真话，再得出一个错结论，而字符串完全对得上。
所以：

- 允许"观察"（`observed`，必须逐字命中）与"推断"（`inference`，明确标为推断）分开写；
- 推断部分**不做任何机器判定**，只是在存储与展示上永远带着"推断（未验证）"的标签，
  让人在审核时看得见；
- 拒绝只发生在"引用查无实据"这一种情形，绝不假装能识别"引用为真但结论错"。

把这条边界写在代码里，是为了让后来的人不会误以为"过了这道校验就等于可信"。

## 为什么是子串，不是模糊匹配

模糊匹配（编辑距离、词袋重合）看起来更宽容，实际更糟：它会把"模型记错了词"判成通过，
而"逐字摘录"恰恰是这条校验唯一能给出确定答案的形态。所以归一化只做**无信息损失**的
那两件事：

1. 去掉空白。模型抄长句时换行、缩进、多一个空格都是常态，而这些都不改变内容；
2. 去掉证据材料里的逐行前缀 `| `。`digest._fence` 用它标注"这是不可信内容"，
   模型摘录时会把前缀一起抄过来——那是展示层的装饰，不是证据本身。

除此之外一个字都不许改：改了就变成"大概像"，而不是"在不在"。

## 与 `origin.py` 的分工

- `origin.py`：seq 存在吗、类型对吗、轮次对吗 → 决定 `Origin` 能不能落盘；
- `evidence.py`：那句原文在不在被引用的 seq 里 → 决定候选能不能生成。

两者互不 import：本模块只认 `SessionEvent` 与 seq 列表，不碰 `Origin` 模型；`origin.py`
也不知道"引用"这个概念。合在一起会让"来源校验"这个已经很重的模块再多一个语义维度。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from universal_agent.agent.context.experience.origin import OriginScope, SessionReader
from universal_agent.agent.context.session.events import SessionEvent, SessionEventType
from universal_agent.agent.kernel.exceptions.errors import SessionError
from universal_agent.agent.kernel.types.fingerprint import canonical_json
from universal_agent.agent.kernel.types.ids import SessionId

# 摘录的最短长度。太短的片段（"ok"、"2"、"Error"）在任何事件里都能命中，
# 于是这道校验退化成"总能通过"——那比没有更糟，因为它看起来像检查过了。
QUOTE_MIN_CHARS = 6
# 摘录的最长长度。超过它的不是"证据引用"，是"把事件抄了一遍"，而抄全文既没有
# 提高可核对性，也让存储与展示变重。
QUOTE_MAX_CHARS = 300

_WHITESPACE = re.compile(r"\s+")
# 证据材料里逐行前缀的形态：`digest._fence` 用 `indent + "| "` 起每一行，
# 行首还可能带缩进（工具输出在 `_render_tool` 里缩进 5 格）。
_FENCE_PREFIX = re.compile(r"^[ \t]*\| ?", re.MULTILINE)


class EvidenceDenial(StrEnum):
    """拒绝原因。稳定标识：日志与测试读它，人读 `detail`。"""

    QUOTE_EMPTY = "quote_empty"
    QUOTE_TOO_SHORT = "quote_too_short"
    QUOTE_TOO_LONG = "quote_too_long"
    NO_SEQ = "no_seq"
    SEQ_MISSING = "seq_missing"
    QUOTE_ABSENT = "quote_absent"


@dataclass(frozen=True, slots=True)
class EvidenceProblem:
    reason: EvidenceDenial
    detail: str


class EvidenceRejected(ValueError):
    """引用查无实据。

    继承 `ValueError` 与 `OriginRejected` 同一个理由：`build_memory_tools` 的 handler
    本来就把 `ValueError` 翻成工具失败，所以记忆层不需要 import 这个类，校验逻辑可以
    独立演进，工具边界也不必多认一个异常类型。
    """

    def __init__(self, problems: Sequence[EvidenceProblem]) -> None:
        self.problems: tuple[EvidenceProblem, ...] = tuple(problems)
        super().__init__(
            "evidence rejected: " + "; ".join(f"{p.reason}: {p.detail}" for p in self.problems)
        )


@dataclass(frozen=True, slots=True)
class VerifiedQuote:
    """通过校验的引用。`seqs` 是**命中的**那几条（可能不止一条都含这段原文）。"""

    quote: str
    seqs: tuple[int, ...]


class EvidenceVerifier(Protocol):
    """装配端口：记忆层只看到这个回调，不知道会话事件长什么样。

    实现方抛 `ValueError`（`EvidenceRejected` 是它的子类）表示"这条引用不成立"。
    """

    async def __call__(self, *, session_id: str, seqs: tuple[int, ...], quote: str) -> None: ...


# ------------------------------------------------------------------ 纯校验


def normalize_quote(text: str) -> str:
    """把摘录归一成"可比"的形态：去围栏前缀、去空白。

    只做这两件不改变内容的事。**不做**同义词替换、模糊匹配、大小写折叠——那些会让
    "像"通过"在"的检验，而这道校验的全部价值就是给出"在不在"的确定答案。
    """
    return _WHITESPACE.sub("", _FENCE_PREFIX.sub("", text))


def event_text(event: SessionEvent) -> str:
    """一条事件里可以被人摘录的全部文字。

    `data` 与消息载荷**都要**：`tool/call` 的参数只在 `data` 里，`tool/result` 的正文
    只在消息载荷里，`user/message` 两边各有一半（结构化字段 + 文本块）。只取一边会
    造成"这段原文明明在事件里，却被判成查无实据"——那是最难解释的一类误拒。

    载荷坏掉时返回 `data` 那一半，不抛：能不能核对由调用方按"有没有命中"处理，
    在这里抛异常会让一条坏日志把整次写入变成崩溃。
    """
    parts: list[str] = [canonical_json(event.data)]
    if event.type in _MESSAGE_EVENT_TYPES:
        try:
            parts.append(event.message().text)
        except SessionError:
            pass
    return "\n".join(parts)


_MESSAGE_EVENT_TYPES = frozenset(
    {
        SessionEventType.USER_MESSAGE,
        SessionEventType.ASSISTANT_MESSAGE,
        SessionEventType.TOOL_RESULT,
        SessionEventType.SYSTEM_MESSAGE,
        SessionEventType.DEVELOPER_MESSAGE,
    }
)


def verify_quote(
    events: Sequence[SessionEvent], *, seqs: Sequence[int], quote: str
) -> VerifiedQuote:
    """`quote` 是否逐字出现在 `seqs` 里的某条事件中。

    只核"在不在"，不核"对不对"——见模块头的边界说明。

    所有问题一次报全（与 `origin.verify_origin` 同一个做法）：先报长度与缺失，
    再报命中失败。只报第一条的话，模型改一处、再被拒一次，一次提炼可能白跑三遍。
    """
    problems: list[EvidenceProblem] = []
    stripped = quote.strip()
    if not stripped:
        problems.append(
            EvidenceProblem(
                EvidenceDenial.QUOTE_EMPTY,
                "没有提供证据摘录：请从被引用的事件里逐字摘一段原文（不要改写、不要总结）",
            )
        )
    elif len(normalize_quote(stripped)) < QUOTE_MIN_CHARS:
        problems.append(
            EvidenceProblem(
                EvidenceDenial.QUOTE_TOO_SHORT,
                f"证据摘录太短（至少 {QUOTE_MIN_CHARS} 个字符）：几个字的片段在任何事件里都能命中，"
                "无法证明引用成立",
            )
        )
    elif len(stripped) > QUOTE_MAX_CHARS:
        problems.append(
            EvidenceProblem(
                EvidenceDenial.QUOTE_TOO_LONG,
                f"证据摘录太长（最多 {QUOTE_MAX_CHARS} 字符）：摘最能支撑结论的那一小段就够",
            )
        )

    if not seqs:
        problems.append(
            EvidenceProblem(
                EvidenceDenial.NO_SEQ,
                "没有引用任何事件：经验必须能追溯到它来自哪一次执行",
            )
        )

    index = {event.seq: event for event in events}
    present = [seq for seq in seqs if seq in index]
    missing = sorted(seq for seq in seqs if seq not in index)
    if missing:
        problems.append(
            EvidenceProblem(
                EvidenceDenial.SEQ_MISSING,
                f"这些 seq 在目标会话里不存在：{missing}（可能属于别的会话，或日志被截断）",
            )
        )

    if problems:
        # 长度/存在性都没过时不必再谈命中：这时候说"原文没找到"只会把真正的原因埋掉。
        raise EvidenceRejected(problems)

    wanted = normalize_quote(stripped)
    hits = tuple(
        seq for seq in sorted(present) if wanted in normalize_quote(event_text(index[seq]))
    )
    if not hits:
        raise EvidenceRejected(
            [
                EvidenceProblem(
                    EvidenceDenial.QUOTE_ABSENT,
                    f"这段原文在引用的 {sorted(present)} 号事件里找不到："
                    "请从工具结果或用户消息里复制一段连续原文（不要改写、不要拼接两处、"
                    "不要跨过截断处的省略号）",
                )
            ]
        )
    return VerifiedQuote(quote=stripped, seqs=hits)


async def verify_quote_in(
    reader: SessionReader,
    *,
    session_id: str,
    seqs: Sequence[int],
    quote: str,
    scope: OriginScope = "self",
) -> VerifiedQuote:
    """决定去读哪份日志，再交给 `verify_quote`。

    `scope="parent"` 只用于后台提炼子会话：它的引用指向父会话。父会话 id 只从
    `SessionMeta.parent_session` 读，不由调用方指定——与 `origin.verify_origin_in`
    同一条约束，理由也一样：让子会话自己挑一份"更权威的日志"这条路不能存在。
    """
    target = session_id
    if scope == "parent":
        try:
            meta = await reader.read_meta(SessionId(session_id))
            if not meta.parent_session:
                raise EvidenceRejected(
                    [
                        EvidenceProblem(
                            EvidenceDenial.NO_SEQ,
                            "当前会话没有父会话：不能引用任何其他会话的事件",
                        )
                    ]
                )
            target = meta.parent_session
        except SessionError as exc:
            raise _denied_open(exc) from None
    try:
        events = await reader.load(SessionId(target))
    except SessionError as exc:
        raise _denied_open(exc) from None
    return verify_quote(events, seqs=seqs, quote=quote)


def build_evidence_verifier(
    reader: SessionReader, *, scope: OriginScope = "self"
) -> EvidenceVerifier:
    """装配用的工厂。`scope` 与 `build_origin_verifier` 必须一致。

    不一致的症状很隐蔽：来源能过（它读父会话），引用却按子会话核对（找不到），
    于是一条真实经验被拒，而错误信息说"原文找不到"——看起来像模型抄错了。
    """

    async def verify(*, session_id: str, seqs: tuple[int, ...], quote: str) -> None:
        await verify_quote_in(reader, session_id=session_id, seqs=seqs, quote=quote, scope=scope)

    return verify


# ------------------------------------------------------------------ 小工具


def _denied_open(exc: SessionError) -> EvidenceRejected:
    """把"日志读不到"翻成引用不成立。**不带** session id 与文件路径：工具结果会被
    模型读到，把本机目录结构写进去是一次泄漏。"""
    del exc  # 只需要"读不到"这个事实，具体原因由上层日志记录
    return EvidenceRejected(
        [EvidenceProblem(EvidenceDenial.SEQ_MISSING, "目标会话的日志无法读取（可能已损坏）")]
    )


__all__ = [
    "QUOTE_MAX_CHARS",
    "QUOTE_MIN_CHARS",
    "EvidenceDenial",
    "EvidenceProblem",
    "EvidenceRejected",
    "EvidenceVerifier",
    "VerifiedQuote",
    "build_evidence_verifier",
    "event_text",
    "normalize_quote",
    "verify_quote",
    "verify_quote_in",
]
