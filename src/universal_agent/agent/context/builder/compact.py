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
import re
from collections.abc import Sequence
from dataclasses import dataclass

from universal_agent.agent.context.builder.builder import estimate_chars, is_tool_call_message
from universal_agent.agent.intelligence.contracts.fold import fold_chunks
from universal_agent.agent.intelligence.contracts.meter import tokens_to_chars
from universal_agent.agent.intelligence.contracts.types import (
    FinishReason,
    Message,
    StreamChunk,
    SystemMessage,
    TextBlock,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from universal_agent.agent.intelligence.routing.registry import CallSpec, LlmRegistry
from universal_agent.agent.intelligence.routing.retry import RetryPolicy, stream_with_retry
from universal_agent.agent.kernel.exceptions.errors import AgentError, ErrorCode
from universal_agent.agent.kernel.types.cancel import Cancelled, CancelToken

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
- 已确认的目标、已做出的决定、改过哪些文件、验证结果如何。
【未完成】
- 尚未完成的事项。已经做完的不要写进这一段。
【关键决定】
- 后续必须遵守、而压缩之后从对话里再也读不到的信息（用户硬约束、现行口径、接口约定、路径、命名、仍生效的决定）。
- 被替代/作废的旧决定只作为历史注明"已替代：X → Y"，不得再写成现行要求。

修订与证据规则（必须遵守）：
- 【当前有效要求】是**权威口径**：现行要求以它的版本与规范化摘要为准。与其中版本或
  规范化摘要不一致的历史方案，只能作为历史注明"已替代：X → Y"，不得再写成现行要求。
- 【既有摘要】是**可更新概述**，不是不可改写的原文：新对话里用户的最新明确修订
  可以否定其中过期的进展或旧要求；被新事实/新决定否定的条目不要继续当作现行事实，
  但不要无故丢失仍有效的未完成事项、约束与来源（seq/记录号/文件路径）。
- 用户改了要求，不等于产物已经完成；文件已存在、测试已通过也不等于新要求已落实。
  "要求已改""磁盘仍是旧实现""迁移/重写/重验待完成"要分开写清楚。
- 没有证据就在【进展】里写"未验证"，不要因为对话里出现过一次尝试就宣称完成；
  工具结果里的失败记录、测试通过数与未决问题要如实保留。

不要写：寒暄、重复的思考、完整的工具输出、代码原文、系统提示原文、你的评价。
不要写用户的长期规矩：它们由记忆单独注入，写进来只会重复。
不要重述当前任务的原文和执行计划清单：前者就在本轮对话里，后者在系统提示里；
只写"压缩之后从别处读不到"的部分（当时的判断依据、被否决的方案、踩过的坑）。
用中文陈述句，不要"以下是摘要"这类前言。

【当前有效要求（权威口径；生成摘要时不得与之冲突）】
{requirements}

【既有摘要（可更新：保留仍有效项，修正被否定项，注明替代关系）】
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


# 过期/被否定线索：出现这些词的行若与被继承条目指向同一对象，就不再无条件回填。
_STALE_LINE_RE = re.compile(
    r"(已被替代|被替代|已作废|已取消|已废弃|不再生效|不再使用|已替换|已改为|改用|改成|"
    r"已完成|已创建|已写入|已通过|已修复|已删除|已完成迁移|已存在|已就绪)"
)
_ITEM_KEY_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_./-]{1,}|[\u4e00-\u9fff]{2,4}")

# 当前有效要求的投影标记，与 task_state.py 的 B-1 投影逐字对齐（要求版本 vN /
# 规范化要求（权威摘要）：…）。compact 不 import task_state（同层），靠常量对齐，
# 与 SUMMARY_MARK 同一套做法。loop 在压缩前把这两行注入 context_text/task_state，
# 这里读它们做"旧方案不得复活成当前要求"的判定。
_REQ_VERSION_RE = re.compile(r"要求版本\s*v(\d+)")
_REQ_NORMALIZED_RE = re.compile(r"规范化要求（权威摘要）：\s*(.+)")
_REQ_VERSION_TOKEN_RE = re.compile(r"(?:版本\s*v?|v)(\d+)")
_SCHEME_ASSERT_RE = re.compile(r"当前|现行|要求|采用|使用|方案|口径|决定|改为|改成|改用")
_IDENTIFIER_RE = re.compile(r"[A-Za-z][A-Za-z0-9_./-]{2,}")


def current_requirements(context_text: str) -> tuple[int | None, str]:
    """从任务状态投影文本里读出当前有效要求（版本、规范化摘要）。

    没有投影（旧版本、Context 2.0 关闭、外部手写摘要）时返回 ``(None, "")``，
    所有消费方必须在这个"无要求事实"的取值下逐字退回旧行为。
    """
    version: int | None = None
    normalized = ""
    for line in (context_text or "").splitlines():
        if version is None:
            match = _REQ_VERSION_RE.search(line)
            if match:
                version = int(match.group(1))
        if not normalized:
            match = _REQ_NORMALIZED_RE.search(line)
            if match:
                normalized = match.group(1).strip()
    return version, normalized


def _item_conflicts_requirements(item: str, version: int | None, normalized: str) -> bool:
    """条目以"当前要求"身份复活了已作废版本/与规范化摘要冲突的历史方案时返回 True。

    两条互补、都刻意保守的判据：
    - 版本：条目自带 ``vN`` / ``版本N`` 标记且 N < 当前要求版本 → 旧方案，stale；
    - 规范化摘要：条目在声明"当前/采用/使用/方案…"，却带着一组与规范化摘要**不相交**
      的专有标识（如 JSON Lines vs SQLite），说明它在复活一个已被现行口径替代的方案。
      只在双方都有专有标识时才判，避免中文描述或缩略把无标识条目误杀。

    ``_item_is_stale`` 已覆盖"条目自带已作废标记"与"上下文有同对象否定线索"；本函数是
    在 B-1 权威要求投影可用时补上的第三道闸，缺投影时永远返回 False（向后兼容）。
    """
    if version is not None:
        for raw in _REQ_VERSION_TOKEN_RE.findall(item):
            if raw.isdigit() and int(raw) < version:
                return True
    if normalized and _SCHEME_ASSERT_RE.search(item):
        item_ids = set(_IDENTIFIER_RE.findall(item.lower()))
        norm_ids = set(_IDENTIFIER_RE.findall(normalized.lower()))
        if norm_ids and item_ids and not (item_ids & norm_ids):
            return True
    return False


def _item_tokens(text: str) -> set[str]:
    joined = " ".join((text or "").lower().split())
    return set(_ITEM_KEY_TOKEN_RE.findall(joined))


def _item_is_stale(item: str, context_text: str) -> bool:
    """条目本身已被标注替代/作废，或上下文中有同对象的"已替代/已完成"新事实。"""
    if any(marker in item for marker in ("已被替代", "已作废", "已取消", "已废弃", "不再生效")):
        return True
    tokens = _item_tokens(item)
    if not tokens:
        return False
    for line in context_text.splitlines():
        if line.strip() == f"- {item}" or line.strip() == item:
            continue
        if not _STALE_LINE_RE.search(line):
            continue
        if tokens & _item_tokens(line):
            return True
    return False


def carry_protected(
    previous: str | None,
    summary: str,
    *,
    context_text: str = "",
    max_items: int = 24,
) -> tuple[str, list[str]]:
    """有界、条件化地补回上一份摘要中仍有效的【未完成】/【关键决定】条目。

    与旧实现的关键区别（任务书 03）：
    - **不再无条件逐字回填**：新摘要里出现"改为/已替代/已完成/已创建/已通过…"等
      否定线索、且与被继承条目指向同一对象时，该旧条目不得再作为现行事实补回；
    - 条目自身带"已被替代/已作废"的只作历史，不补；
    - 单段总数（已有 + 补回）不超过 `max_items` 条，避免摘要再压缩时逐次膨胀；补回幂等。
    """
    if not previous:
        return summary, []
    restored: list[str] = []
    lines = summary.splitlines()
    missing_by_header: dict[str, list[str]] = {}
    context = summary + "\n" + context_text
    # C3：读当前有效要求（B-1 投影）。已作废版本/规范化摘要冲突的历史方案不得
    # 以"当前要求"身份补回 payload；没有投影时 (None, "") 使新判据完全失效。
    req_version, req_normalized = current_requirements(context_text)
    for header in (SECTION_UNFINISHED, SECTION_DECISIONS):
        wanted = section_items(previous, header)
        missing: list[str] = []
        for item in wanted:
            if item in summary:
                continue
            if _item_is_stale(item, context):
                continue
            if _item_conflicts_requirements(item, req_version, req_normalized):
                continue
            missing.append(item)
        existing_count = len(section_items(summary, header))
        budget = max(0, max_items - existing_count)
        missing = missing[:budget]
        if missing:
            missing_by_header[header] = missing
    if not missing_by_header:
        return summary, []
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


def deterministic_summary(
    plan: CompactionPlan,
    limit: int,
    *,
    task_state: str | None = None,
    reason: str = "max_tokens",
) -> str:
    """确定性降级摘要（不追加模型调用）：截断/超时/空输出/无效摘要时使用。

    来源只取已核实的任务状态（目标/待办/约束/阻塞）、上一份摘要里**仍有效**的
    条目，以及对话记录里带约束/决定/失败/验证线索的有界摘录；不锁存被替代的旧
    决定、不复制大段代码或系统提示，首行明确标注降级原因与"未经模型改写"。
    """
    reason_label = {
        "max_tokens": "摘要输出触顶",
        "timeout": "摘要调用超时",
        "empty": "摘要输出为空",
        "invalid": "摘要格式无效",
        "error": "摘要调用失败",
    }.get(reason, reason)
    context_text = (task_state or "") + "\n" + plan.transcript
    req_version, req_normalized = current_requirements(task_state or "")
    protected_items: dict[str, list[str]] = {
        SECTION_UNFINISHED: [],
        SECTION_DECISIONS: [],
    }
    if plan.carried:
        for header in (SECTION_UNFINISHED, SECTION_DECISIONS):
            for item in section_items(plan.carried, header):
                if _item_is_stale(item, context_text):
                    continue
                if _item_conflicts_requirements(item, req_version, req_normalized):
                    continue
                protected_items[header].append(_clip(item, 200))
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
        "已写入",
        "已创建",
    )
    extracted: list[str] = []
    seen: set[str] = set()
    for raw in plan.transcript.splitlines():
        line = raw.strip()
        if not line or line.startswith("```") or line.startswith("[system]"):
            continue
        # 不把大段代码/长行搬进摘要：只留有界摘录行。
        if len(line) > 240 and not any(marker in line for marker in markers):
            continue
        is_user = line.startswith(("[user]", "[developer]"))
        if is_user or any(marker in line for marker in markers):
            clipped = line if len(line) <= 180 else line[:179] + "…"
            if clipped in seen:
                continue
            seen.add(clipped)
            extracted.append("- " + clipped)
    extracted = extracted[-12:]
    marker = (
        f"（摘要生成降级：{reason_label}；以下为程序从任务状态与对话记录确定性摘录，未经模型改写）"
    )
    progress: list[str] = [
        f"- {marker}",
        *extracted,
    ]
    state_lines = [
        line.strip()
        for line in (task_state or "").splitlines()
        if line.strip() and not line.strip().startswith("任务：")
    ]
    if state_lines:
        # 任务状态里的当前事实（约束/子任务/待确认/运行记录）最多带回 8 行。
        progress.append("- 当前任务状态（程序记录）：")
        progress.extend("- " + _clip(line, 160) for line in state_lines[:8])
    sections: list[str] = [
        "【进展】\n" + "\n".join(progress[:16]),
    ]
    unfinished = protected_items[SECTION_UNFINISHED][:6]
    if unfinished:
        sections.append(SECTION_UNFINISHED + "\n" + "\n".join(f"- {item}" for item in unfinished))
    else:
        sections.append(
            SECTION_UNFINISHED + "\n- （见对话记录与任务状态；未验证事项不要当作已完成）"
        )
    decisions = protected_items[SECTION_DECISIONS][:6]
    if decisions:
        sections.append(SECTION_DECISIONS + "\n" + "\n".join(f"- {item}" for item in decisions))
    else:
        sections.append(SECTION_DECISIONS + "\n- （见任务状态中的现行约束与决定）")
    text = "\n".join(sections)
    if len(text) > limit:
        text, _ = compress_summary(text, limit)
        if "摘要生成降级" not in text:
            # 降级标记不可被压缩丢掉：否则降级摘要看起来和正常摘要没有区别。
            budget = max(0, limit - len(marker) - 1)
            if len(text) > budget:
                text = (text[:budget] + "…") if budget > 0 else ""
            text = marker + ("\n" + text if text else "")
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
    # 确定性降级生成（触顶/超时/空输出/无效摘要）时为 True；调用方据此记诊断与告警。
    degraded: bool = False
    # 降级原因：max_tokens / timeout / empty / invalid / error；未降级为 None。
    degraded_reason: str | None = None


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
        threshold_override: int | None = None,
        keep_override: int | None = None,
        carried_seq: int | None = None,
        carried_start_seq: int | None = None,
        carried: str | None = None,
    ) -> CompactionPlan | None:
        """返回 None 表示"这次不用压"。判断全在这里，调用方不需要知道阈值。

        `threshold_override` 是"工具结果压力"这类独立触发线：调用方判定压力已到，
        用更低的字符阈值复用同一套压缩逻辑。保留量仍用 `self._keep`（正常 from-tail
        保留），不随覆盖阈值收紧——这与 `force`（上游 400）刻意不同：压力触发时
        上下文还没满，应当尽量多留近期原文，而不是像 force 那样把保留量砍半。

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
        threshold = self._threshold if threshold_override is None else threshold_override
        if not force and total <= threshold:
            return None

        # 保留量优先级：压力触发的显式覆盖 > force 的收紧 > 常规 keep。
        # 压力压缩必须用独立保留量：全局 compact_keep×max_chars（如 0.4×300k=120k）
        # 可能比压力阈值（90k）还大——压完仍高于阈值，等于白压一次。用阈值的一半
        # 作保留量，压完能真正降下来，才有"折叠旧结果"的实际收益。
        if keep_override is not None:
            keep_budget = keep_override
        elif force:
            # 强制压缩时把保留量收紧到一半：上游说装不下，再按原比例留 35% 可能还是装不下，
            # 结果就是压了一次、重发还是 400，白花一次摘要调用。
            keep_budget = min(self._keep, max(1, total // 2))
        else:
            keep_budget = self._keep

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
        task_state: str | None = None,
        system_prefix: str | None = None,
    ) -> CompactionResult:
        """生成摘要。失败抛 `CompactionError`，由调用方决定"放弃这次压缩"。

        `session_id` 不是可选项：它决定请求能不能被网关路由。漏传的后果不是降级，
        而是一个 400——而压缩失败只会让上下文变长，不会让任何测试变红，所以这个参数
        必须从调用方显式传进来（见 D-030）。

        降级（任务书 03）：截断/超时/空输出/无效摘要不再直接失败或让旧历史继续膨胀，
        统一转为**有界确定性降级摘要**（来自任务状态与对话摘录），标注原因且不追加
        模型调用；重试仍由 `RetryPolicy` 有界约束。

        `system_prefix` 是 warm prefix 优化：传入本会话上一轮真实入院的 system 文本，
        摘要请求会把它逐字放在最前面，使这次辅助调用成为主对话的**字节前缀**——
        provider 的 KV cache 认前缀，于是 system + 工具那一段命中缓存，只有末尾的
        压缩指令与摘要输出按未缓存计费。不传时行为与旧版逐字一致（纯 UserMessage）。
        传的是"已记录的文本"而不是"当前重新组装的 system"：差一个字节前缀就不匹配。
        """
        # 摘要输出上限只能收窄、不能放宽：旧实现 `max(base, summary_tokens)` 会在
        # 调用方把 `UA_LLM_MAX_TOKENS` 配得很大时把输出预留顶出窗口（P2-04）。
        # 取三者最小：配置的 max_tokens、summary_tokens（已按 input_budget 夹过）、
        # 模型声明的输出上限；支持/声明推理占输出配额时再为正文收紧一点。
        params = dict(spec.params)
        configured = params.get("max_tokens")
        base = configured if isinstance(configured, int) and configured > 0 else 0
        summary_limit = self._summary_tokens
        cap = spec.capability
        if cap is not None and cap.max_output_tokens:
            summary_limit = min(summary_limit, cap.max_output_tokens)
        if cap is not None and cap.reasoning_in_output is True:
            summary_limit = max(1, int(summary_limit * 0.75))
        params["max_tokens"] = max(1, min(base, summary_limit) if base > 0 else summary_limit)
        # 只在调用方已经启用推理参数时，对摘要请求单独收紧推理开销（不新增全局参数、
        # 不擅自改写未配置该参数的模型）；该限制只作用于本次摘要副本。
        for key in ("reasoning_effort", "reasoning"):
            if key in params and isinstance(params[key], str) and params[key] != "low":
                params[key] = "low"
        summary_spec = spec.model_copy(update={"params": params})

        # 摘要正文预算（字符）同时受配置 summary_chars、本次 max_tokens 与
        # 已有摘要长度约束；不因为「旧摘要很长」就无限抬高（改为增量保留有效项）。
        carried_len = len(plan.carried or "")
        char_cap = tokens_to_chars(int(params["max_tokens"]))
        base_limit = min(self._summary_chars, max(240, plan.before_chars // 4))
        # 摘要不得比上一份更短（否则连续压缩会逐次丢失仍有效条目），但受配置上限
        # 与本次输出 token 折算的字符上限约束；超限部分交给摘要器/保护块取舍。
        limit = min(max(base_limit, min(carried_len, self._summary_chars)), max(240, char_cap))
        carried = plan.carried or "（无，这是本会话的第一次压缩）"
        # C3：把当前有效要求作为权威口径交给摘要生成器，避免它把已作废版本/冲突方案
        # 写成现行要求。没有投影时给一句中性说明，不改变旧摘要的形状与降级逻辑。
        req_version, req_normalized = current_requirements(task_state or "")
        req_bits: list[str] = []
        if req_version is not None:
            req_bits.append(f"要求版本 v{req_version}")
        if req_normalized:
            req_bits.append(f"规范化要求（权威摘要）：{req_normalized}")
        requirements_block = (
            "\n".join(f"- {bit}" for bit in req_bits)
            if req_bits
            else "- （本会话暂无明确要求版本投影；被替代项只作历史注明）"
        )
        prompt = SUMMARY_PROMPT.format(
            limit=limit,
            carried=carried,
            transcript=plan.transcript,
            requirements=requirements_block,
        )

        # warm prefix：system 逐字重放上一轮入院文本，使摘要请求命中主对话的 KV 缓存。
        # 只在有真实前缀时加这条 system；没有就保持旧形状（单条 UserMessage）。
        summary_messages: list[Message] = []
        if system_prefix:
            summary_messages.append(SystemMessage(content=[TextBlock(text=system_prefix)]))
        summary_messages.append(UserMessage(content=[TextBlock(text=prompt)]))
        request = llm.build_request(
            summary_spec,
            summary_messages,
            session_id=session_id,
        )
        opener = functools.partial(llm.adapter_for(spec.provider).stream, request, cancel=cancel)
        chunks: list[StreamChunk] = []

        def _degrade(reason: str, usage: Usage | None = None) -> CompactionResult:
            if not plan.transcript.strip() and not plan.carried:
                raise CompactionError(
                    f"summarizer degraded ({reason}) and no transcript to degrade from"
                )
            degraded = deterministic_summary(plan, limit, task_state=task_state, reason=reason)
            return CompactionResult(
                summary=degraded,
                usage=usage or Usage(),
                degraded=True,
                degraded_reason=reason,
            )

        try:
            async for chunk in stream_with_retry(opener, self._retry, cancel=cancel):
                chunks.append(chunk)
        except Cancelled:
            raise
        except AgentError as exc:
            if exc.code is ErrorCode.CONTEXT_OVERFLOW:
                # 摘要请求装不进窗口是配置/预算问题，保留给调用方单独告警（不落冷却）。
                raise
            code = str(getattr(exc, "code", "") or "")
            if "TIMEOUT" in code.upper():
                return _degrade("timeout")
            # 网关/提供方硬失败不写降级摘要：保持"失败即不压缩、旧历史完整"的旧不变量，
            # 由调用方记为失败并保留原文；只有截断/超时/空输出/无效结构/错误 finish 才降级。
            raise
        except TimeoutError:
            return _degrade("timeout")

        folded = fold_chunks(chunks)
        text = folded.message.text.strip()
        usage = folded.usage or Usage()
        if folded.finish is FinishReason.MAX_TOKENS:
            # 截断的摘要比没有摘要更危险：它看起来完整，却在中途停止记录事实。
            return _degrade("max_tokens", usage)
        if folded.finish is FinishReason.ERROR:
            detail = folded.error.message if folded.error else "unknown"
            if plan.transcript.strip() or plan.carried:
                return _degrade("error", usage)
            raise CompactionError(f"summarizer returned an error finish: {detail}")
        if not text:
            return _degrade("empty", usage)
        final = text
        has_sections = any(head in final for head in _SECTION_HEADS)
        if (
            has_sections
            and not any(
                section_items(final, header) for header in (SECTION_UNFINISHED, SECTION_DECISIONS)
            )
            and not section_items(final, "【进展】")
        ):
            # 有段标题但所有段都为空：结构无效，转确定性降级摘要。
            return _degrade("invalid", usage)
        # 只有按约定分段输出时才做逻辑压缩：没有段标题的自由文本被 `compress_summary`
        # 当成单个可丢弃块会整段消失（只剩一片省略注记），那比超长摘要更糟。
        if len(final) > limit and has_sections:
            # 只通过受保护段落保留逻辑压缩，避免把【未完成】/【关键决定】从中间切断。
            final, _ = compress_summary(final, limit)
        return CompactionResult(summary=final, usage=usage)


__all__ = [
    "CompactionError",
    "CompactionPlan",
    "CompactionResult",
    "Compactor",
    "carry_protected",
    "carry_unfinished",
    "compress_summary",
    "current_requirements",
    "deterministic_summary",
]
