"""任务工作记忆的混合检索：结构化匹配 + 关键词/BM25 + 有限关联扩展（Context 2.0）。

顺序与边界（任务书要求）：

1. **先校验任务范围与访问权限**：只看当前任务的有效记录与用户显式共享的记录；
   已释放任务默认不可命中。调用方可以再传 `allowed` 谓词（身份/工作区/会话/委派范围）
   做二次过滤，过滤发生在打分之前，绝不先取数后过滤。
2. **结构化匹配**：记录号精确命中、类别过滤、来源中的文件路径/错误码精确命中。
3. **关键词 / BM25**：CJK 单字+二元组、代码符号（按下划线/点/斜杠拆分子词）、
   文件路径与错误码均能命中；不依赖任何分词库。
4. **有限关联扩展**：从前几条命中沿替代/依赖/冲突/证据关系扩展，深度 ≤ 2、
   新增条数有上限、visited 去重，循环引用不会无限查找。
5. **合并去重、排序、按预算截取**：当前生效记录优先；废弃/被替代记录只有在明确
   回顾历史时才返回，并逐条标注历史状态。分页有界（`limit`/`offset`/`max_chars`）。

Embedding 与独立辅助模型**默认关闭**：`embedding=None` 时这条路径零外部调用。
接入点保留为可替换协议；接入后超时、失败、返回空都确定性回退到 BM25/结构化结果，
并在 `notes` 中说明降级，不把检索失败放大成工具失败。
"""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from universal_agent.agent.context.session.task_memory import TaskRecord

_WORD_RE = re.compile(r"[a-z0-9_][a-z0-9_.\-/\\:]*", re.IGNORECASE)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_RECORD_ID_RE = re.compile(r"^R\d+$")
_QUERY_RECORD_ID_RE = re.compile(r"\bR\d+\b")

_HISTORY_WORDS: tuple[str, ...] = (
    "历史",
    "之前",
    "以前",
    "曾经",
    "原来",
    "旧的",
    "废弃",
    "撤销",
    "替代",
    "为什么改",
    "history",
    "superseded",
    "deprecated",
)

DEFAULT_PAGE_MAX_CHARS = 1_800
DEFAULT_EMBED_TIMEOUT_S = 2.0


class EmbeddingProvider(Protocol):
    """可替换的向量化接入点。默认不接入；接入后仅用于有限重排/召回补充。"""

    async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]] | None: ...


class AuxReranker(Protocol):
    """可替换的独立辅助模型重排接入点。默认关闭，不得成为基础功能前置依赖。"""

    async def rerank(self, query: str, candidates: Sequence[str]) -> Sequence[float] | None: ...


@dataclass
class RecallHit:
    id: str
    task_id: str
    kind: str
    text: str
    status: str
    version: int
    author: str
    score: float = 0.0
    source: dict[str, Any] = field(default_factory=dict)
    superseded_by: str | None = None
    note: str = ""


@dataclass
class RecallPage:
    hits: list[RecallHit] = field(default_factory=list)
    total: int = 0
    next_offset: int | None = None
    used_chars: int = 0
    notes: list[str] = field(default_factory=list)
    task_id: str | None = None
    record: dict[str, Any] | None = None


def tokenize(text: str) -> list[str]:
    """不依赖外部分词器的确定性分词：CJK 单字+二元组 + ASCII 词/符号拆分子词。"""
    lowered = (text or "").lower()
    tokens: list[str] = []
    for match in _WORD_RE.finditer(lowered):
        word = match.group(0)
        if word:
            tokens.append(word)
            for part in re.split(r"[._\-/\\:]+", word):
                if part and part != word:
                    tokens.append(part)
    for match in _CJK_RE.finditer(lowered):
        run = match.group(0)
        tokens.extend(run)
        tokens.extend(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _bm25_scores(query_terms: list[str], docs: dict[str, list[str]]) -> dict[str, float]:
    if not query_terms or not docs:
        return {rid: 0.0 for rid in docs}
    k1, b = 1.5, 0.75
    count = len(docs)
    avg_len = sum(len(tokens) for tokens in docs.values()) / max(1, count) or 1.0
    df: dict[str, int] = {}
    for tokens in docs.values():
        for term in set(tokens):
            df[term] = df.get(term, 0) + 1
    scores: dict[str, float] = {}
    unique_query = list(dict.fromkeys(query_terms))
    for rid, tokens in docs.items():
        tf: dict[str, int] = {}
        for token in tokens:
            tf[token] = tf.get(token, 0) + 1
        score = 0.0
        length = len(tokens)
        for term in unique_query:
            freq = tf.get(term, 0)
            if not freq:
                continue
            idf = math.log(1.0 + (count - df.get(term, 0) + 0.5) / (df.get(term, 0) + 0.5))
            denom = freq + k1 * (1.0 - b + b * length / avg_len)
            score += idf * freq * (k1 + 1.0) / denom
        scores[rid] = score
    return scores


def _source_text(record: TaskRecord) -> str:
    source = record.source
    parts = [
        source.type or "",
        source.path or "",
        source.tool or "",
        source.quote or "",
        source.goal_id or "",
    ]
    return " ".join(part for part in parts if part)


def _relation_ids(record: TaskRecord) -> list[str]:
    related: list[str] = []
    related.extend(record.supersedes)
    if record.superseded_by:
        related.append(record.superseded_by)
    related.extend(record.depends_on)
    related.extend(record.conflicts_with)
    for ref in record.evidence:
        if ref.startswith("R") and _RECORD_ID_RE.match(ref):
            related.append(ref)
    return related


def _wants_history(query: str, include_history: bool) -> bool:
    if include_history:
        return True
    lowered = (query or "").lower()
    return any(word in lowered for word in _HISTORY_WORDS)


def search_records(
    records: Sequence[TaskRecord],
    query: str,
    *,
    current_task: str | None,
    include_history: bool = False,
    kinds: Sequence[str] | None = None,
    record_id: str | None = None,
    limit: int = 5,
    offset: int = 0,
    max_chars: int = DEFAULT_PAGE_MAX_CHARS,
    released: set[str] | None = None,
    allowed: Callable[[TaskRecord], bool] | None = None,
) -> RecallPage:
    """同步基础检索（不调用任何模型/向量服务）。"""
    notes: list[str] = []
    released = released or set()
    limit = max(1, min(int(limit), 20))
    offset = max(0, int(offset))
    query = (query or "").strip()
    history = _wants_history(query, include_history)
    kind_filter = {kind for kind in (kinds or []) if kind}

    # 1) 任务范围 + 访问权限过滤（先过滤再打分）。
    scoped: list[TaskRecord] = []
    for record in records:
        if record.task_id in released:
            continue
        if current_task is None and allowed is None:
            # 没有活动任务且未给出显式授权范围：拒绝跨任务取数（不做"全部任务"默认）。
            continue
        if current_task is not None and record.task_id != current_task and not record.shared:
            continue
        if allowed is not None and not allowed(record):
            continue
        if kind_filter and record.kind not in kind_filter:
            continue
        if not record.current and not (history or record_id == record.id):
            continue
        scoped.append(record)
    if not scoped:
        if current_task is None:
            notes.append("当前没有活动任务，任务回查不可用（不会跨任务取数）。")
        else:
            notes.append("当前任务范围内没有匹配的记录或可回查证据。")
        return RecallPage(notes=notes, task_id=current_task)

    # 2) 结构化匹配：精确记录号 / 查询中的记录号 / 路径与错误码。
    ranked_ids: dict[str, float] = {}
    explicit_ids = [record_id] if record_id else []
    explicit_ids.extend(match.group(0) for match in _QUERY_RECORD_ID_RE.finditer(query.upper()))
    by_id = {record.id: record for record in scoped}
    for rid in explicit_ids:
        if rid in by_id:
            ranked_ids[rid] = ranked_ids.get(rid, 0.0) + 100.0

    query_terms = tokenize(query)
    lowered_query = query.lower()
    docs = {record.id: tokenize(record.text + " " + _source_text(record)) for record in scoped}
    bm25 = _bm25_scores(query_terms, docs)
    for record in scoped:
        score = bm25.get(record.id, 0.0)
        lowered_text = record.text.lower()
        source_lower = _source_text(record).lower()
        # 关键词/错误码/路径精确子串命中加成。
        for term in set(query_terms):
            if len(term) < 2 and not _CJK_RE.fullmatch(term or ""):
                continue
            if term and term in lowered_text:
                score += 1.2
            elif term and term in source_lower:
                score += 0.6
        if record_id and record.id == record_id:
            score += 100.0
        if query and query in lowered_text:
            score += 2.0
        if record.kind in lowered_query:
            score += 1.5
        if record.current:
            # 当前生效记录优先于历史版本。
            score += 0.75
        ranked_ids[record.id] = ranked_ids.get(record.id, 0.0) + score

    # 种子只取"查询本身有相关性"的记录：当前记录的 +0.75 是普遍基线，不能把所有
    # 记录都当成种子，否则关联扩展会被 top-3 种子自身占满、等于没扩展。
    seed_order = sorted(
        (rid for rid in ranked_ids if ranked_ids[rid] - (0.75 if by_id[rid].current else 0.0) > 0),
        key=lambda rid: (-ranked_ids[rid], rid),
    )

    # 3) 有限关联扩展：深度 <= 2，最多 8 条；`expanded` / `seen_frontier` 防重复与成环。
    expanded: dict[str, float] = {}
    frontier: list[tuple[str, float, int]] = [
        (rid, 0.35 * ranked_ids[rid], 1) for rid in seed_order[:3]
    ]
    seen_frontier: set[str] = {rid for rid, _, _ in frontier}
    added = 0
    while frontier and added < 8:
        next_frontier: list[tuple[str, float, int]] = []
        for rid, base_score, depth in frontier:
            seed_record = by_id.get(rid)
            if seed_record is None:
                continue
            for related_id in _relation_ids(seed_record):
                if related_id in expanded or related_id in seen_frontier:
                    continue
                related = by_id.get(related_id)
                if related is None:
                    continue
                if not related.current and not history:
                    continue
                seen_frontier.add(related_id)
                expanded[related_id] = max(expanded.get(related_id, 0.0), base_score)
                added += 1
                if depth < 2 and added < 8:
                    next_frontier.append((related_id, base_score * 0.6, depth + 1))
                if added >= 8:
                    break
            if added >= 8:
                break
        frontier = next_frontier

    for rid, score in expanded.items():
        ranked_ids[rid] = ranked_ids.get(rid, 0.0) + score

    candidates = [by_id[rid] for rid in ranked_ids if rid in by_id]
    candidates.sort(
        key=lambda record: (
            0 if record.id in explicit_ids else 1,
            0 if record.current else 1,
            -ranked_ids.get(record.id, 0.0),
            record.id,
        )
    )
    total = len(candidates)

    # 4) 分页 + 字符预算截取。
    page_hits: list[RecallHit] = []
    used_chars = 0
    index = offset
    while index < len(candidates) and len(page_hits) < limit:
        record = candidates[index]
        text = record.text or "（正文已释放）"
        cost = len(text) + 60
        if page_hits and used_chars + cost > max_chars:
            break
        if not page_hits and cost > max_chars:
            text = text[: max(1, max_chars - 60)]
            cost = len(text) + 60
        note = ""
        if record.status == "superseded":
            note = (
                f"历史版本：已被 {record.superseded_by or '新版本'} 替代，不能作为当前要求或方案。"
            )
        elif record.status == "retired":
            note = "历史版本：已撤销。"
        elif record.status == "deprecated":
            note = "历史版本：已释放/废弃。"
        page_hits.append(
            RecallHit(
                id=record.id,
                task_id=record.task_id,
                kind=record.kind,
                text=text,
                status=record.status,
                version=record.version,
                author=record.author,
                score=round(ranked_ids.get(record.id, 0.0), 3),
                source=record.source.model_dump(exclude_none=True),
                superseded_by=record.superseded_by,
                note=note,
            )
        )
        used_chars += cost
        index += 1
    next_offset = index if index < len(candidates) else None
    if total and not page_hits:
        notes.append(f"offset={offset} 超出匹配总数 {total}。")
    return RecallPage(
        hits=page_hits,
        total=total,
        next_offset=next_offset,
        used_chars=used_chars,
        notes=notes,
        task_id=current_task,
    )


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=False))
    norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return dot / norm if norm else 0.0


async def search_records_async(
    records: Sequence[TaskRecord],
    query: str,
    *,
    embedding: EmbeddingProvider | None = None,
    reranker: AuxReranker | None = None,
    timeout_s: float = DEFAULT_EMBED_TIMEOUT_S,
    **kwargs: Any,
) -> RecallPage:
    """带可选增强接入点的检索入口；增强缺失/超时/失败一律回退基础检索。"""
    page = search_records(records, query, **kwargs)
    if not page.hits or not query.strip():
        return page
    if embedding is not None:
        try:
            vectors = await asyncio.wait_for(
                embedding.embed([query, *[hit.text for hit in page.hits]]), timeout=timeout_s
            )
            if vectors and len(vectors) == len(page.hits) + 1:
                query_vec = vectors[0]
                for index, hit in enumerate(page.hits):
                    vector = vectors[index + 1]
                    hit.score = round(hit.score + _cosine(query_vec, vector), 3)
                page.hits.sort(key=lambda hit: (-hit.score, hit.id))
            else:
                page.notes.append("向量检索返回空/维度不符，已回退关键词与结构化结果。")
        except TimeoutError:
            page.notes.append("向量检索超时，已回退关键词与结构化结果。")
        except Exception:
            page.notes.append("向量检索失败，已回退关键词与结构化结果。")
    if reranker is not None:
        try:
            scores = await asyncio.wait_for(
                reranker.rerank(query, [hit.text for hit in page.hits]), timeout=timeout_s
            )
            if scores and len(scores) == len(page.hits):
                for hit, bonus in zip(page.hits, scores, strict=False):
                    hit.score = round(hit.score + float(bonus), 3)
                page.hits.sort(key=lambda hit: (-hit.score, hit.id))
            else:
                page.notes.append("辅助重排不可用，已使用基础排序。")
        except TimeoutError:
            page.notes.append("辅助重排超时，已使用基础排序。")
        except Exception:
            page.notes.append("辅助重排失败，已使用基础排序。")
    return page


def render_recall_page(page: RecallPage, *, include_notes: bool = True) -> str:
    """把检索结果渲染为给主模型看的文本；每条都带记录号、状态与出处。"""
    lines: list[str] = []
    lines.append(f"任务回查（任务 {page.task_id or '（无）'}；当前生效记录优先，历史记录已标注）")
    if not page.hits:
        if page.notes:
            lines.extend(f"- {note}" for note in page.notes)
        else:
            lines.append("没有匹配的记录。可以换关键词、用记录号精确查询，或明确说明要回顾历史。")
        return "\n".join(lines)
    for index, hit in enumerate(page.hits, start=1):
        status = "当前生效" if hit.status == "active" else f"历史（{hit.status}）"
        source_bits: list[str] = []
        source = hit.source or {}
        if source.get("seq") is not None:
            source_bits.append(f"seq={source['seq']}")
        if source.get("path"):
            source_bits.append(f"path={source['path']}")
        if source.get("tool"):
            source_bits.append(f"tool={source['tool']}")
        if source.get("turn") is not None:
            source_bits.append(f"turn={source['turn']}")
        source_text = " ".join(source_bits) or "程序登记"
        origin = "" if hit.task_id == page.task_id else f" · 共享自 {hit.task_id}"
        lines.append(
            f"[{index}] {hit.id} · {hit.kind} · {status} · 版本{hit.version} · 作者{hit.author} · 来源 {source_text}{origin}"
        )
        lines.append(f"    {hit.text}")
        if hit.note:
            lines.append(f"    注：{hit.note}")
    if page.next_offset is not None:
        lines.append(
            f"还有更多匹配（共 {page.total} 条）；继续查看请用 offset={page.next_offset}。"
        )
    else:
        lines.append(f"共 {page.total} 条匹配，已全部列出。")
    if include_notes:
        for note in page.notes:
            lines.append(f"- 提示：{note}")
    return "\n".join(lines)


__all__ = [
    "AuxReranker",
    "EmbeddingProvider",
    "RecallHit",
    "RecallPage",
    "render_recall_page",
    "search_records",
    "search_records_async",
    "tokenize",
]
