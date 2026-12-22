"""工具结果的有界结构化呈现（纯函数，不调用模型）。

这是第一层治理：在工具结果进入会话日志之前，把超长结果压成一个确定性、
可回查的视图。它不替代 SpillStore——完整原文仍然由 SpillStore 落盘；
它只回答"模型这一步最多看多少、省略了什么、去哪里拿全文"。

四类策略：

* ``LOG``：保留真实执行状态（status/exit_code）、错误行及其上下文、首末片段；
* ``JSON``：保留结构骨架、键名、数组长度与首末元素，不保留整棵对象；
* ``FILE``：保留文件行号视图的首末片段与下一段 offset；
* ``TEXT``：普通文本的首末片段。

所有函数都是确定性的：同样的输入永远得到同样的输出，且不产生任何网络调用。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

from universal_agent.model.types import JsonValue
from universal_agent.tool.types import ResultPolicy

_ERROR_RE = re.compile(
    r"(?i)(error|fail|exception|traceback|fatal|critical|denied|timeout|"
    r"错误|失败|异常|超时|拒绝)"
)
_STATUS_RE = re.compile(r"(?i)(status|exit[_-]?code|pid|elapsed|duration|running|exited)")
# 异常线索的收紧口径：只认"错误类名/Traceback/异常语句"，不认含 error 字样的普通正文
# （`error_count=0`、`All 0 errors resolved` 是"无错误"，不能被当成异常线索）。
_CLUE_RE = re.compile(
    r"(?i)(?:^|\s)(?:[a-z_][a-z0-9_]*(?:Error|Exception|Warning):|Traceback\b|"
    r"raise\s+\w+|错误[:：]|失败[:：]|异常[:：])"
)


@dataclass(frozen=True, slots=True)
class ResultDigest:
    """一次有界呈现的结果。"""

    body: str
    original_chars: int
    returned_chars: int
    omitted_chars: int
    policy: ResultPolicy
    status: str
    errors: tuple[str, ...]
    recall: str
    # 异常线索：错误行的代表片段（不是计数）。组合命令末尾 exit_code=0 时，
    # 中段 ModuleNotFoundError 不能因为没有撑到正文而消失——治理头单列它。
    # 缺省空元组：旧调用方逐字不受影响。
    error_clues: tuple[str, ...] = ()
    note: str = ""
    # 重复读提示：已读结果的区间/版本快照，供模型判断是否真需要再读；只用于提示，
    # 绝不替代真实读取请求。三者都可选，缺省时治理头与旧版逐字一致。
    read_range: str = ""
    line_count: int | None = None
    content_version: str = ""


def detect_policy(
    tool: str,
    content: str,
    *,
    is_error: bool,
    value: JsonValue,
) -> ResultPolicy:
    """AUTO 策略的确定性判定；显式策略优先，由调用方直接传入。"""
    if tool == "read_file":
        return ResultPolicy.FILE
    if tool in {"shell", "exec_argv", "shell_output"} or is_error:
        return ResultPolicy.LOG
    stripped = content.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            json.loads(content)
        except (ValueError, TypeError):
            pass
        else:
            return ResultPolicy.JSON
    if isinstance(value, dict) and any(
        key in value for key in ("status", "exit_code", "pid", "job_id")
    ):
        return ResultPolicy.LOG
    return ResultPolicy.TEXT


def repeat_read_fingerprint(tool: str, arguments: Mapping[str, JsonValue]) -> str:
    """只读工具的重复调用指纹；仅用于计数，不改变执行与返回。"""
    try:
        encoded = json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        encoded = repr(arguments)
    return f"{tool}|{encoded}"


_NUMBERED_LINE_RE = re.compile(r"(?m)^\s*(\d+)\|")


def _read_window_hint(
    content: str,
    *,
    arguments: Mapping[str, JsonValue],
    value: JsonValue,
) -> tuple[str, int | None, str]:
    """从 read_file 的参数/结果推导区间与内容指纹；信息不足时返回全空串。

    区间取正文里实际带出的行号（`N|` 前缀），比参数里的 offset/limit 更诚实——
    文件可能比 limit 短。``content_version`` 是这次返回内容的前 8 位 sha256，
    让模型比较两次读取是否真的不同；它不是文件版本、不承诺单调，仅作快照指纹。
    """
    path = arguments.get("path")
    if not isinstance(path, str) or not path:
        return "", None, ""
    offset = _as_positive_int(arguments.get("offset"), default=1)
    limit = _as_positive_int(arguments.get("limit"), default=600)
    total = value.get("lines") if isinstance(value, dict) else None
    total = total if isinstance(total, int) and total > 0 else None
    numbers = [int(match.group(1)) for match in _NUMBERED_LINE_RE.finditer(content)]
    if numbers:
        start, end = min(numbers), max(numbers)
    else:
        start, end = offset, offset + limit - 1
        if total is not None:
            end = min(end, total)
    read_range = f"lines {start}-{end}" + (f"/{total}" if total else "")
    content_version = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()[:8]
    return read_range, total, content_version


def build_digest(
    content: str,
    *,
    policy: ResultPolicy,
    budget_chars: int,
    tool: str,
    arguments: Mapping[str, JsonValue],
    value: JsonValue,
    is_error: bool,
    code: str | None,
) -> ResultDigest:
    """按策略生成有界正文；``budget_chars`` 是正文上限，不含治理头。"""
    budget = max(1, int(budget_chars))
    status = _extract_status(value, is_error=is_error, code=code)
    if policy is ResultPolicy.AUTO:
        policy = detect_policy(tool, content, is_error=is_error, value=value)

    if policy is ResultPolicy.LOG:
        body, errors, recall = _digest_log(content, budget=budget, arguments=arguments, value=value)
    elif policy is ResultPolicy.JSON:
        body, errors, recall = _digest_json(content, budget=budget)
    elif policy is ResultPolicy.FILE:
        body, errors, recall = _digest_file(
            content, budget=budget, arguments=arguments, value=value
        )
    else:
        body, errors, recall = _digest_text(content, budget=budget)

    # LOG 策略的 body 已由 _digest_log 用 _clip_log 做过错误行优先裁剪，这里不再二次 _clip。
    # 非 LOG 策略保持原有 _clip 行为逐字不变。
    if policy is not ResultPolicy.LOG:
        body = _clip(body, budget)
    returned = len(body)
    # 异常线索：只取真实异常（收紧正则），排除 `error_count=0` 这类"无错误"正文。
    # 最多 2 条、单条有界，让 exit_code=0 但中段报错的场景在治理头有一行证据。
    clues = tuple(
        line if len(line) <= 60 else line[:59] + "…" for line in errors if _CLUE_RE.search(line)
    )[:2]
    if policy is ResultPolicy.FILE:
        read_range, line_count, content_version = _read_window_hint(
            content, arguments=arguments, value=value
        )
    else:
        read_range, line_count, content_version = "", None, ""
    return ResultDigest(
        body=body,
        original_chars=len(content),
        returned_chars=returned,
        omitted_chars=max(0, len(content) - returned),
        policy=policy,
        status=status,
        errors=tuple(errors[:5]),
        error_clues=clues,
        recall=recall,
        read_range=read_range,
        line_count=line_count,
        content_version=content_version,
    )


def render_header(
    digest: ResultDigest,
    *,
    spill_path: str | None,
    spill_ok: bool,
    repeat_count: int,
    budget_chars: int | None = None,
) -> str:
    """生成给模型与追踪面板共同使用的治理头。

    ``budget_chars`` 是**整条结果**的硬上限。头本身有上限，且永远不能把正文
    挤到 0：追踪面板要看"前后大小/外置/回查"，模型也要看到至少一段正文。
    """
    parts = [
        "【结果治理】",
        f"策略={digest.policy.value}",
        f"原文={digest.original_chars}字",
        f"显示={digest.returned_chars}字",
        f"省略={digest.omitted_chars}字",
    ]
    if digest.status:
        parts.append(f"状态={digest.status}")
    if digest.errors:
        parts.append(f"错误={len(digest.errors)}条")
        if digest.error_clues:
            # 代表片段单列：exit_code=0 但中段报错时，正文可能裁不到错误行。
            parts.append("异常=" + " | ".join(digest.error_clues))
    if spill_path:
        parts.append(f"全文={spill_path}")
    elif not spill_ok:
        parts.append("全文=未保存完整原文")
    else:
        parts.append("全文=未外置")
    if digest.recall:
        parts.append(f"回查={digest.recall}")
    if repeat_count > 1:
        parts.append(f"重复读取={repeat_count}次")
        # 只提示当次快照的区间/版本，从不写"已读过、无需再读"——是否真读由模型按
        # 当前需要决定；区间/版本帮它判断"这次和上次是不是同一份内容"。
        if digest.read_range:
            parts.append(f"区间={digest.read_range}")
        if digest.content_version:
            parts.append(f"内容版本={digest.content_version}")
    if digest.note:
        parts.append(f"说明={digest.note}")
    header = " ".join(parts) + "\n"

    clue_part = next((p for p in parts if p.startswith("异常=")), None)
    if clue_part is None:
        # 无异常线索：完全沿用原有裁切口径，逐字不变（FILE/JSON/TEXT 与无错误路径）。
        header_cap = (
            min(240, int(budget_chars * 0.4), int(budget_chars) - 32)
            if budget_chars is not None
            else 240
        )
        header_cap = max(1, header_cap)
        if len(header) > header_cap:
            header = _clip(header.rstrip("\n"), header_cap) + "\n"
        return header

    # 有异常线索：它是核心证据，不能被整串 _clip 切成碎片。
    # 按 part 分段，固定元数据 + 线索必保，次要字段（全文/回查/重复/说明）按空间丢弃。
    mandatory_prefixes = ("【结果治理】", "策略=", "原文=", "显示=", "省略=", "状态=", "错误=")
    mandatory = [
        p
        for p in parts
        if p != clue_part and p.startswith(mandatory_prefixes) and not p.startswith("说明=")
    ]
    optional = [
        p
        for p in parts
        if p != clue_part and not p.startswith(mandatory_prefixes) and not p.startswith("说明=")
    ]
    kept = [*mandatory, clue_part]
    core = " ".join(kept) + "\n"
    # 核心必保：cap 至少容纳它（仍不超整条结果预算，给正文留 32 字）。
    room = max(len(core), min(240, (int(budget_chars) - 32) if budget_chars is not None else 240))
    for part in optional:
        candidate = " ".join([*kept, part]) + "\n"
        if len(candidate) <= room:
            kept.append(part)
    header = " ".join(kept) + "\n"
    if len(header) > room:  # 极端小预算：核心也超，只能整串裁（不常见，且此处无线索可保）
        header = _clip(header.rstrip("\n"), max(1, room)) + "\n"
    return header


def _extract_status(value: JsonValue, *, is_error: bool, code: str | None) -> str:
    bits: list[str] = []
    if isinstance(value, dict):
        for key in ("status", "exit_code", "pid"):
            if key in value:
                bits.append(f"{key}={value[key]}")
    if is_error:
        bits.append("error")
    if code:
        bits.append(f"code={code}")
    return " ".join(bits)


def _as_positive_int(value: JsonValue, *, default: int) -> int:
    """从 JsonValue 安全取正整数；非法值退回默认值，不影响治理本身。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _clip(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    if budget <= 8:
        return text[:budget]
    marker = "…[已省略]"
    keep = max(1, budget - len(marker))
    head = keep // 2
    tail = keep - head
    return text[:head] + marker + (text[-tail:] if tail > 0 else "")


def _clip_log(text: str, budget: int) -> str:
    """有界裁剪，但错误行优先：不让中段异常被 _clip 的头尾机械切吞掉。

    `_digest_log` 已把错误行及上下文放进 body，这里只做最后一层长度约束。
    做法：按行标记错误行（_ERROR_RE），先保错误行与状态行，再按预算补普通行；
    超预算时用省略标记，绝不把错误行从中间切掉。
    """
    if len(text) <= budget:
        return text
    lines = text.splitlines()
    error_idx = [i for i, line in enumerate(lines) if _ERROR_RE.search(line)]
    status_idx = [i for i, line in enumerate(lines) if _STATUS_RE.search(line)]
    protected = set(error_idx) | set(status_idx)
    if not protected:
        return _clip(text, budget)

    keep = set(protected)
    body = _mark_gaps(lines, keep)
    if len(body) <= budget:
        return body
    # 错误行本身超预算：按剩余空间逐行裁，每条错误保住前缀，绝不从中间硬切。
    trimmed: list[str] = []
    remain = budget
    for i in sorted(protected):
        if remain <= 1:
            break
        line = lines[i][: max(0, remain - 1)]  # 预留换行
        if len(lines[i]) > len(line):
            line = line[: max(0, len(line) - 1)] + "…" if len(line) > 1 else ""
        if not line:
            break
        trimmed.append(line)
        remain -= len(line) + 1
    return "\n".join(trimmed) if trimmed else text[:budget]


def _mark_gaps(lines: list[str], kept: set[int], marker: str = "…[省略]…") -> str:
    out: list[str] = []
    previous = -1
    for index in sorted(kept):
        if previous >= 0 and index > previous + 1:
            out.append(marker)
        if 0 <= index < len(lines):
            out.append(lines[index])
            previous = index
    if kept and max(kept) < len(lines) - 1:
        out.append(marker)
    return "\n".join(out)


def _digest_log(
    content: str,
    *,
    budget: int,
    arguments: Mapping[str, JsonValue],
    value: JsonValue,
) -> tuple[str, list[str], str]:
    lines = content.splitlines()
    if not lines:
        return "(empty)", [], ""

    status_lines = {index for index, line in enumerate(lines) if _STATUS_RE.search(line)}
    error_lines = {index for index, line in enumerate(lines) if _ERROR_RE.search(line)}
    errors = [lines[index].strip() for index in sorted(error_lines)][:5]

    keep: set[int] = set(range(min(6, len(lines))))
    keep.update(range(max(0, len(lines) - 10), len(lines)))
    keep.update(status_lines)
    for index in sorted(error_lines):
        keep.update(range(max(0, index - 2), min(len(lines), index + 3)))

    body = _mark_gaps(lines, keep)
    if len(body) > budget:
        # 先丢首末冗余，再丢错误上下文，错误行本身永远保留。
        for index in list(range(min(6, len(lines)))) + list(
            range(max(0, len(lines) - 10), len(lines))
        ):
            if index in error_lines or index in status_lines:
                continue
            keep.discard(index)
            body = _mark_gaps(lines, keep)
            if len(body) <= budget:
                break
    if len(body) > budget:
        core = set(status_lines) | set(error_lines)
        body = _mark_gaps(lines, core)

    recall = ""
    job_id = value.get("job_id") if isinstance(value, dict) else None
    if isinstance(job_id, str) and job_id:
        recall = f"shell_output(job_id={job_id})"
    elif "path" in arguments:
        recall = f"read_file(path={arguments['path']})"
    # 最后一裁交给 _clip_log：它按错误行优先，不让 _clip 把中段异常切掉。
    # 注意不能在这里先 _clip——否则传给 _clip_log 的 text 已 <= budget，保护逻辑成死代码。
    return _clip_log(body, budget), errors, recall


def _digest_json(content: str, *, budget: int) -> tuple[str, list[str], str]:
    try:
        parsed = json.loads(content)
    except (ValueError, TypeError):
        return _digest_text(content, budget=budget)

    summary = _json_summary(parsed, depth=0)
    body = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
    while len(body) > budget and isinstance(summary, dict):
        removed = False
        for key in list(summary):
            if key in ("_type", "_count", "_omitted"):
                continue
            summary.pop(key, None)
            removed = True
            body = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
            if len(body) <= budget:
                break
        if not removed:
            break
    # 具体路径由 render_header 的 spill_path 给出；这里不写占位符，避免无外置时误导。
    return _clip(body, budget), [], ""


def _json_summary(value: JsonValue, *, depth: int) -> dict[str, JsonValue]:
    if depth >= 2:
        return {"_type": type(value).__name__, "_preview": _scalar_preview(value, 80)}
    if isinstance(value, dict):
        keys = list(value)[:24]
        items: dict[str, JsonValue] = {
            "_type": "object",
            "_count": len(value),
            "_omitted": max(0, len(value) - len(keys)),
        }
        for key in keys:
            child = value[key]
            if isinstance(child, (dict, list)):
                items[str(key)] = _json_summary(child, depth=depth + 1)
            else:
                items[str(key)] = _scalar_preview(child, 120)
        return items
    if isinstance(value, list):
        head = value[:3]
        tail = value[-3:] if len(value) > 6 else []
        items_list: list[JsonValue] = [
            _json_summary(item, depth=depth + 1)
            if isinstance(item, (dict, list))
            else _scalar_preview(item, 120)
            for item in head
        ]
        for item in tail:
            items_list.append(
                _json_summary(item, depth=depth + 1)
                if isinstance(item, (dict, list))
                else _scalar_preview(item, 120)
            )
        return {
            "_type": "array",
            "_count": len(value),
            "_omitted": max(0, len(value) - len(head) - len(tail)),
            "_items": items_list,
        }
    return {"_type": type(value).__name__, "_preview": _scalar_preview(value, 120)}


def _scalar_preview(value: JsonValue, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return text
    return text[: limit - 6] + "…[略]"


def _digest_file(
    content: str,
    *,
    budget: int,
    arguments: Mapping[str, JsonValue],
    value: JsonValue,
) -> tuple[str, list[str], str]:
    lines = content.splitlines()
    keep: set[int] = set(range(min(20, len(lines))))
    keep.update(range(max(0, len(lines) - 20), len(lines)))
    body = _mark_gaps(lines, keep)

    path = str(arguments.get("path") or "")
    offset = _as_positive_int(arguments.get("offset"), default=1)
    limit = _as_positive_int(arguments.get("limit"), default=600)
    total = value.get("lines") if isinstance(value, dict) else None
    next_offset = offset + limit if isinstance(total, int) and total >= offset + limit else None
    recall = (
        f"read_file(path={path}, offset={next_offset}, limit={limit})"
        if next_offset
        else (f"read_file(path={path})" if path else "")
    )
    return _clip(body, budget), [], recall


def _digest_text(content: str, *, budget: int) -> tuple[str, list[str], str]:
    lines = content.splitlines()
    if not lines:
        return "(empty)", [], ""
    keep: set[int] = set(range(min(12, len(lines))))
    keep.update(range(max(0, len(lines) - 12), len(lines)))
    return _clip(_mark_gaps(lines, keep), budget), [], ""


__all__ = [
    "ResultDigest",
    "build_digest",
    "detect_policy",
    "render_header",
    "repeat_read_fingerprint",
]
