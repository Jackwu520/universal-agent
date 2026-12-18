"""Context 2.0 混合检索与只读回查的契约测试。

覆盖：中文/代码符号/路径/错误码查询、记录号精确命中、任务范围隔离、历史版本标注、
有限关联扩展（深度 <= 2、上限 8、防成环）、分页与字符预算、limit 生效，以及
Embedding/辅助重排默认关闭时的回退语义（超时/失败/维度不符）。
"""

from __future__ import annotations

from universal_agent.agent.context.retrieval.hybrid import (
    DEFAULT_PAGE_MAX_CHARS,
    RecallHit,
    RecallPage,
    render_recall_page,
    search_records,
    search_records_async,
    tokenize,
)
from universal_agent.agent.context.session.task_memory import SourceRef, TaskRecord


def _rec(
    rid: str,
    text: str,
    *,
    task: str = "t1",
    kind: str = "fact",
    author: str = "model",
    status: str = "active",
    source: dict[str, object] | None = None,
    **extra: object,
) -> TaskRecord:
    return TaskRecord(
        id=rid,
        task_id=task,
        kind=kind,
        text=text,
        author=author,
        status=status,
        source=SourceRef(**(source or {})),
        **extra,  # type: ignore[arg-type]
    )


def _ids(page: RecallPage) -> list[str]:
    return [hit.id for hit in page.hits]


def test_cjk_symbols_paths_errors_and_record_id_queries() -> None:
    records = [
        _rec("R1", "金额使用整数分，退款汇总写入 refunds 表", kind="constraint", author="user"),
        _rec(
            "R2",
            "def compute_refund_total(entries): return sum(entry.cents for entry in entries)",
            source={"path": "src/refunds/service.py", "seq": 12},
        ),
        _rec("R3", "构建失败：E_REFUND_OVERFLOW 余额溢出", kind="failure"),
        _rec(
            "R4",
            "已生成交付文件",
            kind="artifact",
            source={"path": "artifacts/final_delivery.md"},
        ),
    ]
    page = search_records(records, "整数分", current_task="t1")
    assert "R1" in _ids(page) and _ids(page)[0] == "R1"
    assert _ids(search_records(records, "compute_refund_total", current_task="t1"))[0] == "R2"
    assert _ids(search_records(records, "src/refunds/service.py", current_task="t1"))[0] == "R2"
    assert _ids(search_records(records, "E_REFUND_OVERFLOW", current_task="t1"))[0] == "R3"
    assert _ids(search_records(records, "artifacts/final_delivery.md", current_task="t1"))[0] == (
        "R4"
    )
    # 记录号精确命中：无论 query 还是 record_id 参数都排在最前，且分数显著更高。
    by_query = search_records(records, "看看 R4 是什么", current_task="t1")
    assert _ids(by_query)[0] == "R4"
    by_param = search_records(records, "", record_id="R4", current_task="t1")
    assert _ids(by_param)[0] == "R4"
    assert by_param.hits[0].score >= 100.0

    tokens = tokenize("整数分 compute_refund_total")
    assert "整数" in tokens and "数分" in tokens and "compute_refund_total" in tokens


def test_scope_isolation_released_and_history_only_when_asked() -> None:
    records = [
        _rec("R1", "当前任务事实 alpha", shared=False),
        _rec("R2", "其他任务私有事实 beta", task="t2", shared=False),
        _rec("R3", "其他任务显式共享事实 gamma", task="t2", shared=True),
        _rec(
            "R4",
            "旧方案使用 JSON Lines 存储",
            status="superseded",
            superseded_by="R5",
        ),
        _rec("R5", "新方案使用 SQLite 存储", source={"seq": 20}),
    ]
    # 当前任务：只含本任务 + 显式共享记录，不混入其他任务私有记录。
    page = search_records(records, "", current_task="t1", limit=20)
    ids = _ids(page)
    assert "R1" in ids and "R3" in ids and "R2" not in ids
    # 释放的任务不参与检索（其记录不再召回；其他任务私有记录仍不可见）。
    released = search_records(records, "", current_task="t1", released={"t1"}, limit=20)
    assert "R1" not in _ids(released) and "R2" not in _ids(released)
    # 没有活动任务：拒绝跨任务取数。
    none = search_records(records, "alpha", current_task=None)
    assert none.hits == []
    assert any("当前没有活动任务" in note for note in none.notes)
    # 明确指定另一个任务：仅允许该任务共享记录（allowed 回调兜底）。
    explicit = search_records(
        records,
        "gamma",
        current_task="t2",
        allowed=lambda record: record.shared and record.task_id == "t2",
    )
    assert _ids(explicit) == ["R3"]

    # 历史版本：默认查询隐藏被替代记录；明确回顾历史时返回并标注。
    default = search_records(records, "JSON Lines 存储", current_task="t1", include_history=False)
    assert "R4" not in _ids(default)
    assert "R5" in _ids(default)
    history = search_records(records, "历史 旧方案 JSON Lines", current_task="t1")
    assert "R4" in _ids(history)
    hit = next(item for item in history.hits if item.id == "R4")
    assert hit.note and "历史版本" in hit.note and "R5" in hit.note
    # 显式 include_history 也返回历史；按记录号直查同样可定位历史版本。
    included = search_records(records, "JSON", current_task="t1", include_history=True)
    assert "R4" in _ids(included)
    by_id = search_records(records, "", current_task="t1", record_id="R4")
    assert _ids(by_id)[0] == "R4"
    # 当前与历史同时命中时当前版本排在前面。
    both = search_records(records, "方案 存储", current_task="t1", include_history=True)
    assert _ids(both).index("R5") < _ids(both).index("R4")


def test_relation_expansion_is_bounded_and_survives_cycles() -> None:
    # 环：R1 -> R2 -> R3 -> R1，种子是 R1。
    cyclic = [
        _rec("R1", "核心关键词 zzseed 方案", depends_on=["R2"]),
        _rec("R2", "中间依赖项详情", depends_on=["R3"]),
        _rec("R3", "末端依赖项详情", depends_on=["R1"]),
        _rec("R4", "完全无关的其他记录 zzz"),
    ]
    page = search_records(cyclic, "zzseed", current_task="t1", limit=10)
    scores = {hit.id: hit.score for hit in page.hits}
    assert set(scores) >= {"R1", "R2", "R3", "R4"}
    # 深度 2 的 R3 仍被关联扩展找到，且关联分数随深度递减；成环不导致无限扩展。
    assert scores["R1"] > scores["R2"] > scores["R3"] > scores["R4"]
    assert page.total == 4

    # 上限 8：12 个关联记录里最多扩 8 条（其余仍以基础分出现）。
    fan = [_rec("R1", "核心关键词 yyseed 主记录", depends_on=[f"R{i}" for i in range(2, 14)])]
    fan.extend(_rec(f"R{i}", f"关联记录 {i}") for i in range(2, 14))
    fan.append(_rec("R20", "无关记录 zzz"))
    fan_page = search_records(fan, "yyseed", current_task="t1", limit=20, max_chars=100_000)
    invariant = next(hit.score for hit in fan_page.hits if hit.id == "R20")
    boosted = [hit.id for hit in fan_page.hits if hit.score > invariant]
    assert boosted[0] == "R1"
    assert len(boosted) == 9  # 1 个种子 + 最多 8 条关联扩展
    assert fan_page.total == len(fan)


def test_pagination_limit_and_char_budget() -> None:
    records = [_rec(f"R{i}", f"共同关键词 pagetoken 条目编号 {i} 的内容") for i in range(1, 21)]
    first = search_records(records, "pagetoken", current_task="t1", limit=3, offset=0)
    assert len(first.hits) == 3 and first.total == 20
    assert first.next_offset == 3
    second = search_records(records, "pagetoken", current_task="t1", limit=3, offset=3)
    assert len(second.hits) == 3 and second.next_offset == 6
    assert set(_ids(first)).isdisjoint(_ids(second))
    # 不传 limit 时也有默认上限（5 条），不是把全部匹配一次倒出来。
    default = search_records(records, "pagetoken", current_task="t1")
    assert len(default.hits) == 5 and default.next_offset == 5

    # 字符预算：命中条目的正文 + 定位开销不超过 max_chars；可继续按 next_offset 翻页。
    tight = search_records(
        records, "pagetoken", current_task="t1", limit=20, offset=0, max_chars=120
    )
    assert 1 <= len(tight.hits) < 20
    assert tight.used_chars <= 120
    assert tight.next_offset is not None
    follow = search_records(
        records,
        "pagetoken",
        current_task="t1",
        limit=20,
        offset=tight.next_offset or 0,
        max_chars=120,
    )
    assert follow.hits and set(_ids(tight)).isdisjoint(_ids(follow))

    beyond = search_records(records, "pagetoken", current_task="t1", offset=100)
    assert beyond.hits == [] and any("超出匹配总数" in note for note in beyond.notes)


async def test_embedding_and_reranker_fallbacks_are_explicit() -> None:
    records = [
        _rec("R1", "退款汇总方案 SQLite"),
        _rec("R2", "退款汇总方案 天气"),
    ]

    class _Embed:
        def __init__(self, mode: str):
            self.mode = mode

        async def embed(self, texts):  # type: ignore[no-untyped-def]
            if self.mode == "timeout":
                raise TimeoutError
            if self.mode == "fail":
                raise RuntimeError("boom")
            if self.mode == "bad":
                return [[0.0]]  # 数量/维度不符
            # query 与 R2 对齐，解耦基础排序。
            return [[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]][: len(texts)]

    class _Rerank:
        def __init__(self, mode: str):
            self.mode = mode

        async def rerank(self, query, candidates):  # type: ignore[no-untyped-def]
            if self.mode == "timeout":
                raise TimeoutError
            if self.mode == "fail":
                raise RuntimeError("boom")
            if self.mode == "bad":
                return [1.0]
            return [0.0] * len(candidates)

    # 基础查询本身有结果；向量超时/失败/维度不符都回退且明确说明。
    for mode, needle in (
        ("timeout", "向量检索超时"),
        ("fail", "向量检索失败"),
        ("bad", "维度不符"),
    ):
        page = await search_records_async(
            records, "退款", current_task="t1", embedding=_Embed(mode)
        )
        assert page.hits
        assert any(needle in note for note in page.notes)

    # 向量成功时按余弦相似度加成并重排。
    boosted = await search_records_async(records, "退款", current_task="t1", embedding=_Embed("ok"))
    assert _ids(boosted)[0] == "R2"

    # 辅助重排超时/失败/数量不符都回退基础排序。
    for mode, needle in (("timeout", "辅助重排超时"), ("fail", "辅助重排失败"), ("bad", "不可用")):
        page = await search_records_async(
            records, "退款", current_task="t1", reranker=_Rerank(mode)
        )
        assert page.hits and any(needle in note for note in page.notes)
    # 空查询/无命中不做额外辅助调用（默认关闭路径零开销）。
    empty = await search_records_async(records, "", current_task="t1", embedding=_Embed("fail"))
    assert empty.hits and not any("向量检索" in note for note in empty.notes)
    # 无命中（当前任务范围为空）时也不调用辅助模型。
    no_hit = await search_records_async(
        [], "zzz_not_found", current_task="t1", embedding=_Embed("fail")
    )
    assert not no_hit.hits and not any("向量检索" in note for note in no_hit.notes)


def test_render_recall_page_marks_status_origin_and_next_page() -> None:
    page = RecallPage(
        hits=[
            RecallHit(
                id="R1",
                task_id="t1",
                kind="constraint",
                text="金额使用整数分",
                status="active",
                version=1,
                author="user",
                score=3.2,
                source={"seq": 3, "type": "user_message"},
            ),
            RecallHit(
                id="R5",
                task_id="t2",
                kind="fact",
                text="共享的接口约定",
                status="active",
                version=1,
                author="program",
                source={"type": "program"},
            ),
            RecallHit(
                id="R7",
                task_id="t1",
                kind="decision",
                text="旧方案 JSON Lines",
                status="superseded",
                version=1,
                author="model",
                superseded_by="R8",
                note="历史版本：已被 R8 替代，不能作为当前要求或方案。",
                source={},
            ),
        ],
        total=9,
        next_offset=3,
        used_chars=260,
        task_id="t1",
    )
    text = render_recall_page(page)
    assert "任务回查（任务 t1" in text
    assert "[1] R1 · constraint · 当前生效 · 版本1 · 作者user · 来源 seq=3" in text
    assert "[2] R5 · fact · 当前生效 · 版本1 · 作者program · 来源 程序登记 · 共享自 t2" in text
    assert "[3] R7 · decision · 历史（superseded）" in text
    assert "注：历史版本：已被 R8 替代" in text
    assert "offset=3" in text and "共 9 条" in text

    empty = render_recall_page(RecallPage(notes=["没有可回查记录。"], task_id=None))
    assert "任务回查（任务 （无）" in empty and "没有可回查记录。" in empty
    assert DEFAULT_PAGE_MAX_CHARS >= 1_000
