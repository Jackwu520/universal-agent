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
from universal_agent.agent.intelligence.contracts.meter import tokens_to_chars
from universal_agent.agent.intelligence.contracts.types import (
    FinishReason,
    Message,
    StreamChunk,
    TextBlock,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from universal_agent.agent.intelligence.routing.registry import CallSpec, LlmRegistry
from universal_agent.agent.intelligence.routing.retry import RetryPolicy, stream_with_retry
from universal_agent.agent.kernel.exceptions.errors import AgentError, ErrorCode
from universal_agent.agent.kernel.types.cancel import CancelToken

# 摘要输入里每条消息的截断长度。工具结果常把结论放在尾部（测试的 "37 passed"、
# 堆栈的最后一行异常），所以超预算时保留头尾两段而不是只留首行；正文是最多 400 字。
_TOOL_CLIP = 400
_TEXT_CLIP = 1_200
# 长工具结果的省略标记。明确写出"原文在会话日志里可追溯"，避免摘要把这中间一段说成
# 已经读过、已经验证过的事实——被省略的内容只是没进摘要，不是没发生过。
_TOOL_OMIT = "…（中间省略，原文见会话日志）…"
# 头尾分配：成功结果对半（命令与结论都重要）；错误结果偏尾部（最终异常最值钱）。
# 取 1/2 与 2/5 这类无语义的简单比例，是为了确定性——同一段文本永远切在同一处。
_TOOL_HEAD_RATIO = 1 / 2
_TOOL_ERR_HEAD_RATIO = 2 / 5
# 失败结果的收尾事实行。`is_error` 决定成败，正文只描述"这次调用打印了什么"：
# 一段全是"✅ 成功"的输出照样可能是失败调用（横幅打完了才非 0 退出）。放在末行是
# 因为模型对日志末行的注意力最高——只靠开头一个标记，实测会被正文的成功字样盖过去。
_TOOL_ERR_NOTE = "[本次工具调用失败（is_error=true）]"

# 摘要消息的固定前缀，由 `SessionLog.compaction()` 写到正文最前面。
# 这里不 import session 层（builder 不该依赖 session），所以只能靠这个常量对齐；
# `tests/integration/test_compaction.py` 里有一条用例把两边钉在一起，防它单独漂移。
SUMMARY_MARK = "【上下文已压缩】"

SUMMARY_PROMPT = """下面是一个编程智能体与用户的对话记录，即将被压缩成摘要。

请输出一段不超过 {limit} 字的摘要，严格按下面三段组织，段标题逐字保留：

【进展】
- 已确认的目标、已做出的决定、被否决的方案及原因、改过哪些文件、验证结果如何。
【未完成】
- 尚未完成的事项。已经做完的不要写进这一段。
【关键决定】
- 后续必须遵守、而压缩之后从对话里再也读不到的信息（用户硬约束、现行口径、接口约定、路径、命名、被替代方案的结论）。

保护规则（必须遵守）：
- 【既有摘要】里的【未完成】与【关键决定】条目必须逐字保留，不得删减、合并或改写；
  只有被明确新决定替代的条目才可改写，并注明替代关系与出处。
- 没有证据就在【进展】里写"未验证"，不要因为对话里出现过一次尝试就宣称完成；
  工具结果里的失败记录、测试通过数与未决问题要如实保留。

不要写：寒暄、重复的思考、完整的工具输出、代码原文、你的评价。
不要写用户的长期规矩（例如"不要动某个目录"）：它们由记忆单独注入，写进来只会重复。
不要重述当前任务的原文和执行计划清单：前者就在本轮对话里，后者在系统提示里；
只写"压缩之后从别处读不到"的部分（当时的判断依据、被否决的方案、踩过的坑）。
用中文陈述句，不要"以下是摘要"这类前言。

【既有摘要（必须完整继承）】
{carried}

【新的对话记录】
{transcript}"""


def summary_body(text: str) -> str:
    """把摘要消息的固定前缀剥掉，只留摘要正文。

    带前缀的整段文本是给模型看的（它得知道这不是用户刚说的话），但重新摘要时
    前缀没有信息量，且会白白吃掉字数预算。
    """
    stripped = text.strip()
    if not stripped.startswith(SUMMARY_MARK):
        return stripped
    _, _, body = stripped.partition("\n\n")
    return body.strip() or stripped


SECTION_UNFINISHED = "【未完成】"
SECTION_DECISIONS = "【关键决定】"
# 摘要的段标题。顺序即生成顺序，也是压缩时"谁先让位"的逆序——
# 后两段（未完成 / 关键决定）是压缩之后从别处再也读不到的信息，一个字都不许动。
_SECTION_HEADS = ("【进展】", SECTION_UNFINISHED, SECTION_DECISIONS)


def compress_summary(text: str, limit: int) -> tuple[str, bool]:
    """把**注入用**的摘要压进 `limit`，返回 (文本, 是否压缩过)。

    为什么需要它在注入侧而不是只在生成侧：`summary_chars` 约束的是"这次压缩生成多长"，
    而注入侧是一条没有上限的路——外部手改过的摘要、旧版本按更大 `summary_chars` 生成的
    摘要，都能原样塞进请求。system 与摘要都不参与裁剪，两者无界就等于预算无界。

    压缩顺序按信息价值：先丢【进展】（压缩之后模型还能从近期对话看到一部分），
    【未完成】与【关键决定】逐字保留。两段本身就超过 `limit` 时**让它们超**，
    只把【进展】整段摘掉——宁可超出额度，也不能把"还没做完"和"当初为什么这么定"丢掉。

    这是个纯函数（给定 text 与 limit 结果唯一），所以它不破坏"请求可从日志复现"：
    与 `builder.keep_last_images` 同性质——注入时改写视图，日志里留的是原件。
    """
    if limit <= 0 or len(text) <= limit:
        return text, False

    head, sep, body = text.partition("\n\n")
    if not sep:  # 没有前缀（外部手写的摘要）：整段都是正文
        head, body = "", text
    blocks = _section_blocks(body)
    critical = [
        (head_, block)
        for head_, block in blocks
        if head_ in (SECTION_UNFINISHED, SECTION_DECISIONS)
    ]
    optional = [
        (head_, block)
        for head_, block in blocks
        if head_ not in (SECTION_UNFINISHED, SECTION_DECISIONS)
    ]

    fixed = sum(len(block) + 2 for _, block in critical)
    prefix = len(head) + len(sep or "\n\n") + 24  # 24 = 明示行预留
    room = limit - prefix - fixed
    kept: list[str] = []
    used = 0
    trimmed = 0
    for _, block in optional:
        if used + len(block) + 2 <= room:
            kept.append(block)
            used += len(block) + 2
        else:
            trimmed += len(block)
    note = f"…（【进展】因上下文预算省略 {trimmed} 字）" if trimmed else ""
    parts = [*kept, *(block for _, block in critical)]
    if note:
        parts.append(note)
    result = f"{head}{sep or ''}" + "\n\n".join(parts) if head else "\n\n".join(parts)
    return result, True


def _section_blocks(body: str) -> list[tuple[str, str]]:
    """按段标题切块，保持原顺序。没有标题的开头部分以 `("")` 记。

    `section_items` 只取某一段里的 `- ` 条目；这里要的是整段原文——压缩时保留的是
    "这一段说了什么"，不只是"它列了几条"。
    """
    blocks: list[tuple[str, list[str]]] = []
    current: list[str] = []
    current_head = ""
    for line in body.splitlines():
        stripped = line.strip()
        if stripped in _SECTION_HEADS:
            if current or current_head:
                blocks.append((current_head, current))
            current_head, current = stripped, [line]
            continue
        current.append(line)
    if current or current_head:
        blocks.append((current_head, current))
    return [(head_, "\n".join(lines).strip("\n")) for head_, lines in blocks]


def section_items(text: str, header: str) -> list[str]:
    """抠出某个段落下以 `- ` 开头的条目。段落不存在或没按格式写，返回空列表。

    只认行首的 `- `：摘要正文里出现的破折号（例如文件名里的）不该被当成条目。
    """
    items: list[str] = []
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("【") and stripped.endswith("】"):
            # 同一个段落出现两次时两次都收（自动补回会追加第二个【未完成】）。
            inside = stripped == header
            continue
        if inside and stripped.startswith("- "):
            items.append(stripped[2:].strip())
    return items


def carry_protected(previous: str | None, summary: str) -> tuple[str, list[str]]:
    """把上一份摘要的【未完成】与【关键决定】缺失条目逐字补回新摘要。

    与 `carry_unfinished` 同一思路，但把"关键决定"也纳入机器校验：被替代的旧方案、
    用户硬约束与口径如果只在上一份摘要里出现，而新摘要漏写了，模型之后就会把旧方案
    当现行方案或重复试错。只补"新摘要里一个字都找不到"的条目；补回幂等。
    """
    if not previous:
        return summary, []
    restored: list[str] = []
    lines = summary.splitlines()
    missing_by_header: dict[str, list[str]] = {}
    for header in (SECTION_UNFINISHED, SECTION_DECISIONS):
        wanted = section_items(previous, header)
        missing = [item for item in wanted if item not in summary]
        if missing:
            missing_by_header[header] = missing
    if not missing_by_header:
        return summary, []
    # 从后往前处理段标题插入，避免前一次插入改变后一个标题的行号。
    for header in (SECTION_UNFINISHED, SECTION_DECISIONS):
        missing_items = missing_by_header.get(header)
        if not missing_items:
            continue
        restored.extend(missing_items)
        inserted = False
        for index, line in enumerate(lines):
            if line.strip() == header:
                lines[index + 1 : index + 1] = [f"- {item}" for item in missing_items]
                inserted = True
                break
        if not inserted:
            block = header + "\n" + "\n".join(f"- {item}" for item in missing_items)
            lines.extend(["", *block.splitlines()])
    return "\n".join(lines), restored


def deterministic_summary(plan: CompactionPlan, limit: int) -> str:
    """摘要器输出触顶/截断时的确定性降级摘要（不追加模型调用）。

    保留上一份摘要的受保护段落原文，并从对话记录里按确定性规则抽取带约束/决定/
    失败/验证线索的行。它比模型摘要粗糙，但不会把未完成事项或关键决定说成已完成。
    """
    protected_blocks: list[str] = []
    if plan.carried:
        for header, block in _section_blocks(plan.carried):
            if header in (SECTION_UNFINISHED, SECTION_DECISIONS) and block.strip():
                protected_blocks.append(block.strip())
    extracted: list[str] = []
    markers = (
        "必须",
        "禁止",
        "不要",
        "不得",
        "决定",
        "改用",
        "改成",
        "约束",
        "验收",
        "passed",
        "failed",
        "通过",
        "失败",
        "错误",
        "未完成",
        "TODO",
    )
    for raw in plan.transcript.splitlines():
        line = raw.strip()
        if not line:
            continue
        is_user = line.startswith(("[user]", "[developer]"))
        if is_user or any(marker in line for marker in markers):
            extracted.append("- " + (line if len(line) <= 180 else line[:179] + "…"))
    # 取最近的条目：越接近当前状态越相关。
    extracted = extracted[-16:]
    progress = [
        "- （摘要生成被截断，以下为程序从对话记录确定性摘录，未经模型改写）",
        *extracted,
    ]
    blocks = [("【进展】", "【进展】\n" + "\n".join(progress))]
    for block in protected_blocks:
        header = block.splitlines()[0].strip()
        blocks.append((header, block))
    present = {header for header, _ in blocks}
    if SECTION_UNFINISHED not in present:
        blocks.append(
            (
                SECTION_UNFINISHED,
                SECTION_UNFINISHED + "\n- （见对话记录与任务状态；未验证事项不要当作已完成）",
            )
        )
    if SECTION_DECISIONS not in present:
        blocks.append(
            (SECTION_DECISIONS, SECTION_DECISIONS + "\n- （见任务状态中的现行约束与决定）")
        )
    ordered = [block for header, block in blocks if header == "【进展】"] + [
        block for header, block in blocks if header != "【进展】"
    ]
    text = "\n".join(ordered)
    if len(text) > limit:
        text, _ = compress_summary(text, limit)
    return text


def carry_unfinished(previous: str | None, summary: str) -> tuple[str, list[str]]:
    """把上一份摘要里的【未完成】条目补进新摘要，返回 (摘要, 被补回的条目)。

    为什么需要这一步：第二次压缩时，模型很容易把"还没做完的事"当成"进展"写掉
    ——它只是读到了一段文字，没有"这件事真的结束了"的证据。而这恰好是长期运行
    里最贵的一类丢失：任务在摘要里被标记为完成，于是永远不会再被捡起来。

    所以这里不依赖模型守约，做**机器校验**：上一份里有的、这一份里一个字都找不到的，
    原样补回去。补回是幂等的——下一轮它又会成为"上一份"的一部分。
    """
    if not previous:
        return summary, []
    wanted = section_items(previous, SECTION_UNFINISHED)
    if not wanted:
        return summary, []
    missing = [item for item in wanted if item not in summary]
    if not missing:
        return summary, []

    lines = summary.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == SECTION_UNFINISHED:
            lines[index + 1 : index + 1] = [f"- {item}" for item in missing]
            return "\n".join(lines), missing
    # 模型没按格式输出：补在末尾。多一段总比无声丢掉强。
    block = SECTION_UNFINISHED + "\n" + "\n".join(f"- {item}" for item in missing)
    return summary.rstrip() + "\n\n" + block, missing


class CompactionError(AgentError):
    code = ErrorCode.COMPACT_FAILED


@dataclass(frozen=True, slots=True)
class CompactionPlan:
    """一次压缩要做的事。`start_seq`/`end_seq` 是日志里的遮蔽区间（闭区间）。

    `carried` 是上一份摘要的正文（已剥掉前缀）。它**不走 transcript**，理由有两条：

    1. `_line()` 对普通消息按 `_TEXT_CLIP` 裁剪，而摘要上限 1800 字——把它当普通
       消息渲染，每压一次就被切掉约三分之一，且切掉的恰好是尾部的「未完成事项」。
    2. `_render()` 超预算时保留靠后的行。摘要在 targets 里排第一，是**第一个**被
       丢掉的——而"上下文越接近溢出，越需要这份摘要"。

    两次都发生在同一个函数里，症状都是静默的。所以它不参与渲染，单独作为
    prompt 的固定前置段：不裁剪、不截断，上限由 `summary_chars` 保证有界。
    """

    start_seq: int
    end_seq: int
    transcript: str
    before_chars: int
    units: int
    carried: str | None = None


@dataclass(frozen=True, slots=True)
class CompactionResult:
    summary: str
    usage: Usage
    # 确定性降级生成（摘要器输出触顶/截断）时为 True；调用方据此记诊断与告警。
    degraded: bool = False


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


def _tool_result_body(text: str, *, is_error: bool) -> str:
    """把工具结果压进 `_TOOL_CLIP`，短结果原样、长结果保留头尾。

    为什么不再只取首行：真实工具结果把结论放在尾行——测试的 `37 passed`、
    堆栈最后的 `ValueError`、多个 TextBlock 里第二块的 `RESULT`。只留首行等于
    让摘要生成器看不到结论，却被要求写出"验证结果如何"（见 SUMMARY_PROMPT）。

    分配策略（确定性，无语义分析）：
    - 整段不超过预算：原样返回，多行结构与全部 TextBlock 拼接内容一并保留。
    - 超预算：头 + 省略标记 + 尾，总长恰好等于预算。成功头尾对半，错误偏尾
      （`is_error` 是既有契约字段，不据文本自行改判成功/失败）。
    - 空白/空串：沿用旧语义返回空串，由 `_line` 给出 `[工具结果] `。
    """
    if not text.strip():
        return ""
    if len(text) <= _TOOL_CLIP:
        return text
    ratio = _TOOL_ERR_HEAD_RATIO if is_error else _TOOL_HEAD_RATIO
    # 标记本身占预算；余下的按 ratio 分头尾，尾部拿走除法余数（偏向结论）。
    room = _TOOL_CLIP - len(_TOOL_OMIT)
    head_size = int(room * ratio)
    tail_size = room - head_size
    return text[:head_size] + _TOOL_OMIT + text[-tail_size:]


def _line(message: Message) -> str:
    if isinstance(message, ToolResultMessage):
        body = _tool_result_body(message.text, is_error=message.is_error)
        if not message.is_error:
            return f"[工具结果] {body}"
        # `is_error` 是契约字段，必须让**摘要模型**看到，而不是只拿来决定裁剪比例：
        # 真实 CLI 常常先打印"部署成功"横幅再以非 0 退出，失败正文里一个字都不提失败。
        # 实测（qwen3.5:4b）只在开头加标记不够——模型仍照正文写"全部成功"；把失败事实
        # 同时放在**末尾**（模型对末行最敏感）才稳定读出失败，且不否定正文里的部分进展。
        return f"[工具结果·失败] {body}\n{_TOOL_ERR_NOTE}"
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
        input_token_budget: int | None = None,
        retry: RetryPolicy | None = None,
    ) -> None:
        self._threshold = threshold_chars
        self._keep = keep_chars
        self._summary_chars = summary_chars
        self._transcript_chars = transcript_chars
        # 摘要请求自身也是请求：`transcript_chars=40_000` 与 `summary_tokens=3_072` 是
        # 写死的，在 4k 窗口上一次摘要调用的输入就是窗口的 4 倍，必然 400、压缩永久失败。
        # 给了 `input_token_budget`（由 `effective_input_budget` 算好）就把两者夹进预算；
        # 不给时（默认）行为与以前逐字一致。
        self._input_token_budget = input_token_budget
        if input_token_budget is not None:
            summary_tokens = max(1, min(summary_tokens, input_token_budget))
        self._summary_tokens = summary_tokens
        self._retry = retry or RetryPolicy(max_attempts=2, base_delay=0.5, max_delay=2.0)

    @property
    def threshold_chars(self) -> int:
        return self._threshold

    def plan(
        self,
        nodes: Sequence[tuple[int, Message]],
        *,
        force: bool = False,
        carried_seq: int | None = None,
        carried_start_seq: int | None = None,
        carried: str | None = None,
    ) -> CompactionPlan | None:
        """返回 None 表示"这次不用压"。判断全在这里，调用方不需要知道阈值。

        `force=True` 只在一种情况下传进来：上游已经用 400 明确说装不下了。
        此时**本地估算说没超也不作数**——估算按字符算，网关按 token 算，
        代码类内容 1 token 能装 3~4 个字符，估得越乐观，这个差距越大。

        `carried_seq` 是"当前可见的那份摘要"的节点身份 seq。它由调用方从日志里
        取出（最后一条 compaction 事件的 seq），而不是在这里靠识别文本前缀猜——
        猜错一次就等于把上一份摘要静默丢进裁剪管道。

        `carried_start_seq` 是同一份摘要那条 `surface.replace` 的原区间起点。为什么
        需要它：摘要节点的身份 seq 是"摘要事件自身的 seq"（写在日志末尾，比它取代的
        原文都大），而 `fold_surface_nodes` 把它放在原区间起点处。如果二次压缩恰好把
        这份摘要和它后面保留区的一小段原文一起压掉，按节点 seq 直接取最小/最大会得到
        `start=摘要事件 seq`、`end=较旧消息 seq`，即 start > end 的非法区间（日志里
        直接报 SESSION_CORRUPT）。所以旧摘要被一起压掉时，新区间必须从旧摘要原先遮蔽
        的起点开始，端点只取非摘要节点里的最大 seq——不能反过来把保留区里比摘要事件
        更早的消息一并遮掉。

        `carried` 是同一份摘要的**正文**，同样由调用方从日志事件读。为什么要多传一个
        已经能从 `targets` 里找到的东西：裁剪会把摘要节点遮蔽掉，那时它已经不在
        `targets` 里，按 seq 查找得到 None——新摘要于是以为自己是"第一次压缩"，
        把旧摘要整段丢掉，而它看起来完全正常，只是少了一部分历史。`carried_seq`
        仍然要传，但只用来把它从 transcript 里跳过（否则它会被 `_TEXT_CLIP` 切掉尾巴）。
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

        # 区间端点不能直接取 targets[0] / targets[-1] 的 seq：旧摘要节点被折叠放在
        # 区间起点处，身份 seq 却是日志末尾的摘要事件 seq，二次压缩时第一个节点的 seq
        # 反而大于后面的原文节点，会算出 start > end 的非法区间。按"旧摘要是否被一起
        # 压掉"分别取端点，见 `carried_start_seq` 的说明。
        seqs = [seq for unit in targets for seq, _ in unit]
        summary_targeted = carried_seq is not None and carried_seq in seqs
        regular = [seq for seq in seqs if seq != carried_seq] if summary_targeted else seqs
        if not regular:
            # 只剩旧摘要一组：压了也不减少任何原文，没有收益。
            return None
        end_seq = max(regular)
        if summary_targeted and carried_start_seq is not None and carried_start_seq <= end_seq:
            start_seq = carried_start_seq
        else:
            start_seq = min(seqs)
        before = sum(_unit_chars(unit) for unit in targets)
        # 上一份摘要必须仍然参与区间端点计算（它的 seq 就是 start_seq 时才能被遮蔽），
        # 但不参与渲染：内容改由 `carried` 直接带进 prompt。
        body = carried
        if body is None and carried_seq is not None:
            for unit in targets:
                for seq, message in unit:
                    if seq == carried_seq:
                        body = summary_body(message.text)
                        break
                if body is not None:
                    break
        return CompactionPlan(
            start_seq=start_seq,
            end_seq=end_seq,
            transcript=self._render(targets, skip_seq=carried_seq if body else None),
            before_chars=before,
            units=len(targets),
            carried=body,
        )

    def _render(
        self, units: Sequence[Sequence[tuple[int, Message]]], *, skip_seq: int | None = None
    ) -> str:
        lines = [_line(message) for unit in units for seq, message in unit if seq != skip_seq]
        if not lines:
            return ""
        # 摘要请求的输入同样受 token 预算约束：用与 token 估算同源的 CJK 感知换算
        # 折回**保守**字符上限（按全中文 1 字/token），与静态上限取小。别再乘
        # `CHARS_PER_TOKEN=2.5`：全中文场景会把输入放宽约 2.5 倍（P2-05）。
        # 没有 `input_token_budget` 时就是原来的 `transcript_chars`。
        limit = self._transcript_chars
        if self._input_token_budget is not None:
            limit = min(limit, tokens_to_chars(self._input_token_budget))
        total = sum(len(line) + 1 for line in lines)
        if total <= limit:
            return "\n".join(lines)

        # 超预算时保留靠后的行：它们更接近当前状态。切点放在行边界，不切在句子中间。
        kept: list[str] = []
        size = 0
        for line in reversed(lines):
            if size + len(line) + 1 > limit:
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
        # 摘要长度按被压缩内容的比例定，但**不得小于上一份摘要**（Context 2.0 / D2）：
        # 旧实现只取 `min(summary_chars, max(240, before//4))`，连续压缩时摘要逐次变短，
        # 上一份里的关键决定被静默截掉。现在以上一份摘要长度为下限，且截断时只丢
        # 【进展】，受保护段落逐字保留。
        carried_len = len(plan.carried or "")
        limit = max(min(self._summary_chars, max(240, plan.before_chars // 4)), carried_len)
        carried = plan.carried or "（无，这是本会话的第一次压缩）"
        prompt = SUMMARY_PROMPT.format(limit=limit, carried=carried, transcript=plan.transcript)
        # 摘要输出上限只能收窄、不能放宽：旧实现 `max(base, summary_tokens)` 会在
        # 调用方把 `UA_LLM_MAX_TOKENS` 配得很大时把输出预留顶出窗口（P2-04）。
        # 现在取三者最小：
        #   1) 调用方配置的 `max_tokens`（若有）——不能被摘要请求擅自抬高；
        #   2) `summary_tokens`——已由 `__init__` 按 `input_token_budget` 夹过；
        #   3) 模型声明的输出上限 `capability.max_output_tokens`（若有）。
        params = dict(spec.params)
        configured = params.get("max_tokens")
        base = configured if isinstance(configured, int) and configured > 0 else 0
        summary_limit = self._summary_tokens
        cap = spec.capability
        if cap is not None and cap.max_output_tokens:
            summary_limit = min(summary_limit, cap.max_output_tokens)
        params["max_tokens"] = max(1, min(base, summary_limit) if base > 0 else summary_limit)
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
            # Context 2.0 / D3：不再直接放弃压缩（随后进入冷却、旧历史继续膨胀），
            # 而是做确定性降级——保留上一份受保护段落 + 从对话记录按规则摘录线索行，
            # 不追加模型调用、不无限重试；没有可用记录时才按失败放弃。
            if not plan.transcript.strip() and not plan.carried:
                raise CompactionError("summarizer hit max_tokens and no transcript to degrade from")
            degraded = deterministic_summary(plan, limit)
            return CompactionResult(summary=degraded, usage=folded.usage or Usage(), degraded=True)
        if folded.finish is FinishReason.ERROR:
            detail = folded.error.message if folded.error else "unknown"
            raise CompactionError(f"summarizer returned an error finish: {detail}")
        if not text:
            raise CompactionError("summarizer returned an empty summary")
        final = text
        # 只有按约定分段输出时才做逻辑压缩：没有段标题的自由文本被 `compress_summary`
        # 当成单个可丢弃块会整段消失（只剩一片省略注记），那比超长摘要更糟。
        if len(final) > limit and any(head in final for head in _SECTION_HEADS):
            # 只通过受保护段落保留逻辑压缩，避免把【未完成】/【关键决定】从中间切断。
            final, _ = compress_summary(final, limit)
        return CompactionResult(summary=final, usage=folded.usage or Usage())


__all__ = [
    "CompactionError",
    "CompactionPlan",
    "CompactionResult",
    "Compactor",
    "carry_protected",
    "carry_unfinished",
    "compress_summary",
    "deterministic_summary",
]
