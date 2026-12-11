"""上下文压缩：把最早的一段对话折叠成摘要。

为什么不是"删掉旧消息"。删掉之后模型不知道发生过什么，会重新问一遍用户已经回答过的问题，
或者把已经改好的文件再改一次——而日志里看不出任何异常，因为"模型变笨了"不会报错。
摘要保留"发生过什么"，只丢掉"逐字是怎么说的"。

为什么不是"每个 step 都检查"。压缩本身是一次 LLM 调用。step 之间的增长主要来自工具结果，
量有限；真正把它撑爆的是**跨 turn 的累积**。所以只在 turn 开头判断一次，
既够用，也不会让一个 turn 的耗时翻倍。

为什么写事件而不是删日志。被遮蔽的消息仍然留在 jsonl 里（影子计费与事后审计需要它），
`surface.replace` 只是告诉折叠函数"这一段不要再发给模型"。所以压缩是**可逆的**：
换一个更宽松的预算重放，历史仍在。

两条硬约束（与 `ContextBuilder` 同源）：

1. 压缩区间的边界必须落在**消息组**边界上。切在 assistant(tool_calls) 与它的 tool 结果之间，
   请求会引用不存在的 `tool_call_id`，直接 400。
2. 摘要生成失败时**必须放弃这次压缩**。没有摘要就遮蔽，等于把历史删了还假装压过。
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from dataclasses import dataclass

from universal_agent.agent.context.builder.builder import estimate_chars, is_tool_call_message
from universal_agent.agent.intelligence.contracts.fold import fold_chunks
from universal_agent.agent.intelligence.contracts.types import (
    FinishReason,
    Message,
    StreamChunk,
    TextBlock,
    Usage,
    UserMessage,
)
from universal_agent.agent.intelligence.routing.registry import CallSpec, LlmRegistry
from universal_agent.agent.intelligence.routing.retry import RetryPolicy, stream_with_retry
from universal_agent.agent.kernel.exceptions.errors import AgentError, ErrorCode
from universal_agent.agent.kernel.types.cancel import CancelToken

# 摘要输入里每条消息的截断长度。工具结果留首行足够——"读了哪个文件、报了什么错"都在首行，
# 而正文是模型当时要看的东西，不是它以后要记住的东西。
_TOOL_CLIP = 400
_TEXT_CLIP = 1_200

SUMMARY_PROMPT = """下面是一个编程智能体与用户的对话记录，即将被压缩成摘要。

请输出一段不超过 {limit} 字的摘要，只保留后续工作必需的事实：
- 用户的目标与明确要求（包括"不要做什么"）；
- 已经做出的决定，以及被否决的方案和原因；
- 创建或修改过的文件路径，以及改了什么地方；
- 验证结果：哪些测试/命令通过了，哪些失败了，报错内容是什么；
- 尚未完成的事项。

不要写：寒暄、重复的思考、完整的工具输出、代码原文、你的评价。
用中文陈述句，直接输出摘要正文，不要标题，不要"以下是摘要"这类前言。

对话记录：
{transcript}"""


class CompactionError(AgentError):
    code = ErrorCode.COMPACT_FAILED


@dataclass(frozen=True, slots=True)
class CompactionPlan:
    """一次压缩要做的事。`start_seq`/`end_seq` 是日志里的遮蔽区间（闭区间）。"""

    start_seq: int
    end_seq: int
    transcript: str
    before_chars: int
    units: int


@dataclass(frozen=True, slots=True)
class CompactionResult:
    summary: str
    usage: Usage


def _group(nodes: Sequence[tuple[int, Message]]) -> list[list[tuple[int, Message]]]:
    """按"assistant(tool_calls) + 它的 tool 结果"分组，规则与 ContextBuilder 一致。"""
    units: list[list[tuple[int, Message]]] = []
    for node in nodes:
        if node[1].role == "tool" and units and is_tool_call_message(units[-1][0][1]):
            units[-1].append(node)
            continue
        units.append([node])
    return units


def _unit_chars(unit: Sequence[tuple[int, Message]]) -> int:
    return sum(estimate_chars([message]) for _, message in unit)


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _line(message: Message) -> str:
    if message.role == "tool":
        body = _clip(message.text.splitlines()[0] if message.text.strip() else "", _TOOL_CLIP)
        return f"[工具结果] {body}"
    return f"[{message.role}] {_clip(message.text, _TEXT_CLIP)}"


class Compactor:
    def __init__(
        self,
        *,
        threshold_chars: int,
        keep_chars: int,
        summary_chars: int = 1_800,
        summary_tokens: int = 3_072,
        transcript_chars: int = 40_000,
        retry: RetryPolicy | None = None,
    ) -> None:
        self._threshold = threshold_chars
        self._keep = keep_chars
        self._summary_chars = summary_chars
        self._summary_tokens = summary_tokens
        self._transcript_chars = transcript_chars
        self._retry = retry or RetryPolicy(max_attempts=2, base_delay=0.5, max_delay=2.0)

    @property
    def threshold_chars(self) -> int:
        return self._threshold

    def plan(
        self, nodes: Sequence[tuple[int, Message]], *, force: bool = False
    ) -> CompactionPlan | None:
        """返回 None 表示"这次不用压"。判断全在这里，调用方不需要知道阈值。

        `force=True` 只在一种情况下传进来：上游已经用 400 明确说装不下了。
        此时**本地估算说没超也不作数**——估算按字符算，网关按 token 算，
        代码类内容 1 token 能装 3~4 个字符，估得越乐观，这个差距越大。
        """
        # system 永远不参与压缩：它不在历史里，是请求的头部。把它算进候选会
        # 让区间从一个比后续节点都大的 seq 开始（system 是后入院的），得到
        # start > end 的非法区间；就算区间合法，遮掉 system 之后模型会一条规则
        # 都没有地继续干活。这一条必须在 plan 里挡，而不是指望调用方先滤好——
        # 调用方漏一次就是日志损坏。
        nodes = [node for node in nodes if node[1].role != "system"]

        units = _group(nodes)
        if len(units) < 3:
            # 少于三组：最坏情况就是全留，压了也没收益，反而多花一次调用。
            return None
        total = sum(_unit_chars(unit) for unit in units)
        if not force and total <= self._threshold:
            return None

        # 强制压缩时把保留量收紧到一半：上游说装不下，再按原比例留 35% 可能还是装不下，
        # 结果就是压了一次、重发还是 400，白花一次摘要调用。
        keep_budget = self._keep if not force else min(self._keep, max(1, total // 2))

        # 从尾部往前保留：越靠近现在的消息越重要，这不是权衡，是上下文的本义。
        kept = 0
        cut = len(units)
        for index in range(len(units) - 1, -1, -1):
            size = _unit_chars(units[index])
            if kept and kept + size > keep_budget:
                break
            kept += size
            cut = index

        targets = units[:cut]
        if len(targets) < 2:
            return None

        start_seq = targets[0][0][0]
        end_seq = targets[-1][-1][0]
        before = sum(_unit_chars(unit) for unit in targets)
        return CompactionPlan(
            start_seq=start_seq,
            end_seq=end_seq,
            transcript=self._render(targets),
            before_chars=before,
            units=len(targets),
        )

    def _render(self, units: Sequence[Sequence[tuple[int, Message]]]) -> str:
        lines = [_line(message) for unit in units for _, message in unit]
        if not lines:
            return ""
        total = sum(len(line) + 1 for line in lines)
        if total <= self._transcript_chars:
            return "\n".join(lines)

        # 超预算时保留靠后的行：它们更接近当前状态。切点放在行边界，不切在句子中间。
        kept: list[str] = []
        size = 0
        for line in reversed(lines):
            if size + len(line) + 1 > self._transcript_chars:
                break
            kept.append(line)
            size += len(line) + 1
        kept.reverse()
        return "（更早的部分已省略）\n" + "\n".join(kept)

    async def summarize(
        self,
        plan: CompactionPlan,
        *,
        llm: LlmRegistry,
        spec: CallSpec,
        cancel: CancelToken | None = None,
        session_id: str | None = None,
    ) -> CompactionResult:
        """生成摘要。失败抛 `CompactionError`，由调用方决定"放弃这次压缩"。

        `session_id` 不是可选项：它决定请求能不能被网关路由。漏传的后果不是降级，
        而是一个 400——而压缩失败只会让上下文变长，不会让任何测试变红，所以这个参数
        必须从调用方显式传进来（见 D-030）。
        """
        # 摘要长度按被压缩内容的比例定，而不是永远写 1800 字。
        # 否则压 2000 字符的历史会得到一篇 1100 字的摘要——比省下来的还长。
        limit = min(self._summary_chars, max(240, plan.before_chars // 4))
        prompt = SUMMARY_PROMPT.format(limit=limit, transcript=plan.transcript)
        # 摘要不能沿用主对话的 `max_tokens`：那个值通常按"一次回答"配（比如 1024），
        # 而摘要要覆盖整段历史，还要算上模型自己的思考 token。被 `max_tokens` 截断的摘要
        # 会在句子中间断掉——它看起来像正常摘要，但把信息丢在了最不该丢的地方。
        params = dict(spec.params)
        configured = params.get("max_tokens")
        base = configured if isinstance(configured, int) and configured > 0 else 0
        params["max_tokens"] = max(base, self._summary_tokens)
        summary_spec = spec.model_copy(update={"params": params})

        request = llm.build_request(
            summary_spec,
            [UserMessage(content=[TextBlock(text=prompt)])],
            session_id=session_id,
        )
        opener = functools.partial(llm.adapter_for(spec.provider).stream, request, cancel=cancel)
        chunks: list[StreamChunk] = []
        async for chunk in stream_with_retry(opener, self._retry, cancel=cancel):
            chunks.append(chunk)

        folded = fold_chunks(chunks)
        text = folded.message.text.strip()
        if folded.finish is FinishReason.MAX_TOKENS:
            # 截断的摘要比没有摘要更危险：它看起来完整，却在中途停止记录事实。
            raise CompactionError("summarizer hit max_tokens; summary would be truncated")
        if folded.finish is FinishReason.ERROR:
            detail = folded.error.message if folded.error else "unknown"
            raise CompactionError(f"summarizer returned an error finish: {detail}")
        if not text:
            raise CompactionError("summarizer returned an empty summary")
        return CompactionResult(summary=text[: self._summary_chars], usage=folded.usage or Usage())


__all__ = ["CompactionError", "CompactionPlan", "CompactionResult", "Compactor"]
