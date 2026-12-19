"""A3：关键词检索的精度与召回。

这一组守的是一条具体的失败：**检索退化成 `recent(N)`**。

旧实现里中文按单字切分、只要重合度 > 0 就入选，于是任何中文查询都能撞上任何中文
记忆——一段二十字的用户消息里必然有"的/是/个/在"，而记忆里也有。实测中
「帮我把今天下午的会议纪要整理成邮件发出去」与「aaaaaaaa」返回的是**同一批记录**，
都是最近写入的四条。标题写着"相关记忆"，内容是"最新记忆"，而模型分不出来。

所以这里同时钉两个方向，缺一不可：

- **误匹配率**：无关查询必须返回空，尤其是"最近写入但无关"的那几条。
- **召回率**：正常的中文/英文/混合查询必须还能找到该找到的事实。只把阈值抬高
  让前者变绿，是把问题从"噪音"换成"查不到"，而后者更隐蔽。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from universal_agent.agent.context.memory.providers.store import (
    MemoryStore,
    min_overlap,
    searchable_text,
    tokenize,
)

# 一组"最近写入但与任何具体任务都无关"的事实：它们是误匹配的主要来源。
# 刻意让它们与下面几条查询**零词面重合**——否则测出来的就不是"时间新不构成相关性"，
# 而是"某个实词恰好也出现在噪音里"。
_RECENT_NOISE = (
    "项目根目录是 /work",
    "用户偏好中文回答，代码保持原样",
    "缓存用 Redis，不要设过期时间",
    "CI 在 GitHub Actions 上跑",
)


def _store_with(tmp_path: Path, *texts: str) -> MemoryStore:
    store = MemoryStore(tmp_path / "memory.jsonl")
    for text in texts:
        store.remember(text, kind="fact")
    return store


# ————————————————————————— 切分 —————————————————————————


def test_english_is_split_by_word() -> None:
    assert tokenize("Redis CACHE on port 6379") == ["redis", "cache", "on", "port", "6379"]


def test_chinese_is_split_into_bigrams() -> None:
    """二元组：三个字给两个词，四个字给三个。"""
    assert tokenize("部署") == ["部署"]
    assert tokenize("部署方式") == ["部署", "署方", "方式"]
    assert tokenize("会议纪要") == ["会议", "议纪", "纪要"]


def test_single_chinese_char_is_dropped() -> None:
    """单字不携带信息，不参与匹配——这是旧实现误匹配的根源。"""
    assert tokenize("的") == []
    assert tokenize("我 的 书") == []
    assert tokenize("看这个文件") == ["看这", "这个", "个文", "文件"]


def test_mixed_language_keeps_both_kinds() -> None:
    """中英混写：英文词与中文二元组都在，顺序是"先英文后中文"（两趟正则）。"""
    assert tokenize("用 Redis 缓存") == ["redis", "缓存"]
    assert tokenize("改 deploy.sh 端口") == ["deploy", "sh", "端口"]


# ————————————————————————— 闸门 —————————————————————————


def test_min_overlap_rises_with_query_length() -> None:
    """短查询要 1 个命中，长查询要更多——长句里的填充词必须被数量抵消。"""
    assert min_overlap(1) == 1
    assert min_overlap(5) == 1
    assert min_overlap(6) == 2
    assert min_overlap(9) == 2
    assert min_overlap(10) == 3
    assert min_overlap(50) == 3


def test_empty_query_returns_nothing(tmp_path: Path) -> None:
    """空查询不返回全部：那等于"这次没有条件"，而调用方会当成"这些都相关"。"""
    store = _store_with(tmp_path, "缓存用 Redis")

    assert store.search("") == []
    assert store.search("   ") == []
    assert store.search("，。！") == []


def test_single_chinese_char_query_returns_nothing(tmp_path: Path) -> None:
    store = _store_with(tmp_path, "缓存用 Redis")

    assert store.search("缓") == []


# ————————————————————————— 误匹配 —————————————————————————


def test_unrelated_long_chinese_query_returns_nothing(tmp_path: Path) -> None:
    """核心回归：这条查询以前会返回最近写入的四条事实。"""
    store = _store_with(tmp_path, *_RECENT_NOISE)

    assert store.search("帮我把今天下午的会议纪要整理成邮件发出去") == []


def test_random_ascii_query_returns_nothing(tmp_path: Path) -> None:
    store = _store_with(tmp_path, *_RECENT_NOISE)

    assert store.search("aaaaaaaa") == []


def test_recent_but_unrelated_records_never_ride_along(tmp_path: Path) -> None:
    """时间新不是相关性。这条把"旧的相关"与"新的无关"放在一起。"""
    store = _store_with(tmp_path, "部署用 uvicorn 起在 8000 端口", *_RECENT_NOISE)

    found = store.search("uvicorn 端口")

    assert [record.text for record in found] == ["部署用 uvicorn 起在 8000 端口"]


def test_no_match_is_empty_not_recent(tmp_path: Path) -> None:
    """查不到就是查不到——不回退到 `recent()`。"""
    store = _store_with(tmp_path, *_RECENT_NOISE)

    assert store.search("量子色动力学的重整化群方程") == []


# ————————————————————————— 召回 —————————————————————————


def test_natural_chinese_query_finds_the_fact(tmp_path: Path) -> None:
    store = _store_with(tmp_path, *_RECENT_NOISE, "会议纪要模板放在 docs/meeting.md")

    found = store.search("帮我把今天下午的会议纪要整理成邮件发出去")

    assert [record.text for record in found] == ["会议纪要模板放在 docs/meeting.md"]


def test_short_chinese_query_still_recalls(tmp_path: Path) -> None:
    """短查询是 1 个命中就够——把阈值设成"必须两个词"会让"备份"查不到"备份用 robocopy"。"""
    store = _store_with(tmp_path, "备份用 robocopy 增量同步")

    assert [record.text for record in store.search("备份")] == ["备份用 robocopy 增量同步"]
    assert [record.text for record in store.search("备份怎么做")] == ["备份用 robocopy 增量同步"]


def test_english_query_recalls(tmp_path: Path) -> None:
    store = _store_with(tmp_path, "deploy with uvicorn on port 8000")

    assert [record.text for record in store.search("uvicorn port")] == [
        "deploy with uvicorn on port 8000"
    ]


def test_mixed_query_recalls(tmp_path: Path) -> None:
    store = _store_with(tmp_path, "缓存用 Redis，默认 6379 端口")

    assert len(store.search("Redis 缓存怎么配")) == 1


def test_tags_participate_in_matching(tmp_path: Path) -> None:
    """标签本来就是给检索用的关键词。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("起在 8000 端口", tags=("deploy",), kind="fact")

    assert len(store.search("deploy")) == 1


# ————————————————————————— 排序与数量 —————————————————————————


def test_more_overlap_ranks_first(tmp_path: Path) -> None:
    store = _store_with(
        tmp_path,
        "部署用 uvicorn",
        "部署用 uvicorn 起在 8000 端口，改端口要动 deploy.sh",
    )

    found = store.search("uvicorn 端口 deploy")

    assert found[0].text.startswith("部署用 uvicorn 起在 8000 端口")


def test_similar_records_are_distinguished(tmp_path: Path) -> None:
    """两条只差一个词的记录，查询要能挑中正确的那条，而不是两条都返回。"""
    store = _store_with(tmp_path, "测试用 pytest 跑单元测试", "测试用 playwright 跑浏览器")

    found = store.search("playwright 浏览器")

    assert [record.text for record in found] == ["测试用 playwright 跑浏览器"]


def test_limit_caps_the_result(tmp_path: Path) -> None:
    store = _store_with(
        tmp_path, *[f"部署细节 {index}：uvicorn 端口 {index}" for index in range(6)]
    )

    assert len(store.search("部署 uvicorn", limit=2)) == 2


# ————————————————————————— 与注入侧的契约 —————————————————————————


def test_searchable_text_includes_tags_and_conditions(tmp_path: Path) -> None:
    from universal_agent.agent.context.memory.providers.store import (
        AppliesTo,
        ExperienceMeta,
        Origin,
    )

    store = MemoryStore(tmp_path / "memory.jsonl")
    record = store.remember(
        "先确认文件存在再读取",
        tags=("文件",),
        kind="experience",
        experience=ExperienceMeta(
            type="solution",
            conditions=("目标文件可能不存在",),
            applies_to=AppliesTo(),
            origin=(Origin(session_id="s1", seqs=(1,)),),
        ),
    )

    text = searchable_text(record)

    assert "先确认文件存在再读取" in text
    assert "文件" in text
    assert "目标文件可能不存在" in text


def test_kind_filter_still_applies(tmp_path: Path) -> None:
    """A3 改的是打分，不是分流：`kind="fact"` 的收窄必须照旧。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("部署用 uvicorn", kind="fact")
    store.remember("部署前先跑测试", kind="rule")

    found = store.search("部署", kind="fact")

    assert [record.text for record in found] == ["部署用 uvicorn"]


@pytest.mark.parametrize("query", ["部署", "部署方式", "部署用 uvicorn"])
def test_exclude_still_applies_before_scoring(tmp_path: Path, query: str) -> None:
    """排除发生在打分之前，否则 `limit` 的名额会被排除项占掉。"""
    store = MemoryStore(tmp_path / "memory.jsonl")
    store.remember("部署用 uvicorn", kind="fact")

    assert store.search(query, exclude=("fact",)) == []


@pytest.mark.parametrize(
    "query",
    ["外设连不上怎么弄", "USB 设备连接失败", "串口连不上", "怎么弄才能连上"],
)
def test_reworded_query_recalls_known_fact(tmp_path: Path, query: str) -> None:
    """P1-2：用户换说法问同一件事时，受控同义词应补上召回。"""
    store = _store_with(tmp_path, "USB 转串口恢复连接", *_RECENT_NOISE)
    assert [r.text for r in store.search(query)] == ["USB 转串口恢复连接"]


def test_synonym_expansion_does_not_bring_back_unrelated_noise(tmp_path: Path) -> None:
    """同义词只能在查询侧补召回，不能把"最近写入但无关"的记录也拉回来。"""
    store = _store_with(tmp_path, *_RECENT_NOISE)
    assert store.search("外设连不上怎么弄") == []
    assert store.search("量子色动力学的重整化群方程") == []
