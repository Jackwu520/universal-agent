"""新闻世界的契约：标题聚类、摘要诚实度、配额轮转、部分失败仍可用。

这个文件里最值钱的两组测试，样本都来自 2026-12-10 真机抓的 226 条标题：

- `REAL_SAME_EVENT_PAIRS`：真实**同一事件**被两家写得完全不同。它们的 bigram
  Jaccard 只有 0.271~0.474——这个数字说明中文科技媒体的标题改写幅度有多大，
  也说明初版把阈值定在 0.45 是纯粹的臆测（真机 150 条零合并）。
- `REAL_TRAP_PAIRS`：标题撞车但**不是**同一件事。`Anthropic 椭圆曲线密码学弱点`
  与 `英伟达结盟打通 Agent 上下文` 共享两个大厂名，相似度 0.267，只靠阈值必误判。
  所以聚类必须有时间窗——这是被数据逼出来的设计，不是加着好看的。

如果哪天有人觉得阈值可以随便调，这两组会立刻红。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from universal_agent.tool.types import ActionStatus
from universal_agent.world.news.model import (
    MIN_SUMMARY_CHARS,
    NewsDigest,
    NewsItem,
)
from universal_agent.world.news.providers.fake import FakeNewsProvider
from universal_agent.world.news.providers.rss import (
    CLUSTER_THRESHOLD,
    FEEDS,
    RssNewsProvider,
    _clean_text,
    _parse_time,
    cluster_items,
    rank_items,
    similarity,
)
from universal_agent.world.news.seam import (
    WEEKLY,
    NewsError,
    NewsSeam,
)
from universal_agent.world.news.tools import (
    WeeklyArgs,
    build_news_tools,
)

# —————————————————————— 真机样本 ——————————————————————

# 同一事件、两家不同措辞。左：真实抓到的标题，右：同一件事的另一家写法。
REAL_SAME_EVENT_PAIRS = (
    (
        "找吃饭、健身等各种搭子，小红书内测社交新产品PhaseNow",
        "消息称小红书内测社交新产品 PhaseNow，主打成长陪伴、找搭子",
        0.474,
    ),
    (
        "阿里HappyWan，打到了字节的商业腹地",
        "实测阿里 HappyWan，我终于体会到了 AI 拍大片的快乐",
        0.286,
    ),
    (
        "SpaceX亚利桑那州超算园区项目获批，相关社区投资总额预计达1640亿美元",
        "SpaceX 亚利桑那 6GW 超算园区获土地用途许可：投资约 500 亿美元，2027 年动工",
        0.271,
    ),
)

# 标题撞车但不是同一件事。第二对的相似度 0.267 高于阈值 0.25——只有时间窗能挡住。
REAL_TRAP_PAIRS = (
    (
        "Anthropic 和 OpenAI 先后发现椭圆曲线密码学弱点",
        "用户与 Claude 聊天时威胁 Anthropic，被 Anthropic 举报到警方",
    ),
    (
        "Anthropic 和 OpenAI 先后发现椭圆曲线密码学弱点",
        "英伟达、微软、OpenAI 结盟打通 Agent 上下文！Anthropic 缺席",
    ),
)

RSS_BODY = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>t</title>
<item>
  <title>Nano Banana 3 上手实测：出图质感差一口气</title>
  <link>https://example.invalid/a</link>
  <pubDate>Wed, 10 Dec 2026 08:00:00 +0800</pubDate>
  <description>&lt;p&gt;__LONG__&lt;/p&gt;</description>
</item>
<item>
  <title>第二个条目</title>
  <link>https://example.invalid/b</link>
  <pubDate>Wed, 10 Dec 2026 09:00:00 +0800</pubDate>
  <description>点击查看原文&gt;</description>
</item>
</channel></rss>
""".replace("__LONG__", "正文" * 60).encode("utf-8")

ATOM_BODY = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>t</title>
<entry>
  <title>Atom 条目</title>
  <link rel="alternate" href="https://example.invalid/atom-1"/>
  <updated>2026-12-10T08:00:00Z</updated>
  <summary>这是一段足够长的正文摘要，用来验证 Atom 的 summary 能被正确取出并清洗。</summary>
</entry>
</feed>
""".encode()


def _provider(handler, *, feeds=None, **kwargs) -> RssNewsProvider:
    return RssNewsProvider(
        feeds=feeds or [("a", "https://a.invalid/rss"), ("b", "https://b.invalid/rss")],
        user_agent="test-agent",
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


class _Ctx:
    cancel = None


# —————————————————————— ① 相似度与聚类 ——————————————————————


def test_real_same_event_titles_clear_the_threshold() -> None:
    """真同题的相似度必须过阈值——否则聚类在真机上就是死的（初版正是如此）。"""
    for left, right, _expected in REAL_SAME_EVENT_PAIRS:
        score = similarity(left, right)
        assert score >= CLUSTER_THRESHOLD, f"{score:.3f} < {CLUSTER_THRESHOLD}: {left}"


def test_similarity_reported_numbers_are_not_invented() -> None:
    """锁住实测值。数字变了说明分词或归一化被改了，那时该重新量一遍真机数据。"""
    for left, right, expected in REAL_SAME_EVENT_PAIRS:
        assert abs(similarity(left, right) - expected) < 0.02, left


def test_same_event_clusters_into_one_with_coverage_two() -> None:
    now = datetime.now(UTC)
    left, right, _ = REAL_SAME_EVENT_PAIRS[0]
    merged = cluster_items(
        [
            NewsItem(title=left, url="u1", source="jiemian", published=now),
            NewsItem(title=right, url="u2", source="ithome", published=now - timedelta(hours=2)),
        ]
    )
    assert len(merged) == 1
    assert merged[0].coverage == 2
    # `also_in` 只列**非主来源**，主来源看 `source`，两者合起来才是完整来源集
    assert {merged[0].source, *merged[0].also_in} == {"ithome", "jiemian"}


def test_trap_pair_with_high_similarity_is_blocked_by_time_window() -> None:
    """0.267 > 阈值 0.25，纯靠标题必合并；时间窗是唯一的挡板。"""
    now = datetime.now(UTC)
    left, right = REAL_TRAP_PAIRS[1]
    assert similarity(left, right) >= CLUSTER_THRESHOLD  # 前提：确实超过阈值

    apart = cluster_items(
        [
            NewsItem(title=left, url="u1", source="solidot", published=now),
            NewsItem(title=right, url="u2", source="infoq", published=now - timedelta(days=6)),
        ]
    )
    assert len(apart) == 2, "相隔 6 天不应合并"

    same_day = cluster_items(
        [
            NewsItem(title=left, url="u1", source="solidot", published=now),
            NewsItem(title=right, url="u2", source="infoq", published=now - timedelta(hours=3)),
        ]
    )
    assert len(same_day) == 1, "同一时间窗内标题高度相似，接受这一次合并"


def test_merged_item_content_comes_from_one_member() -> None:
    """标题、链接、摘要必须同源。

    初版取 head 的 title/url + best 的 summary，于是 jiemian 的链接配着
    "IT之家 12 月 10 日消息"开头的摘要——点进去看到的文章和摘要不是同一篇。
    """
    now = datetime.now(UTC)
    left, right, _ = REAL_SAME_EVENT_PAIRS[0]
    merged = cluster_items(
        [
            NewsItem(
                title=left,
                url="https://jiemian.invalid/1",
                source="jiemian",
                published=now,
                summary="短导语。",
            ),
            NewsItem(
                title=right,
                url="https://ithome.invalid/1",
                source="ithome",
                published=now - timedelta(hours=2),
                summary="IT之家 12 月 10 日消息，" + "详细正文" * 30,
            ),
        ]
    )
    only = merged[0]
    assert only.source == "ithome"
    assert only.url == "https://ithome.invalid/1"
    assert only.title == right
    assert only.summary.startswith("IT之家")
    # 时间仍然取簇内最新的那条，方便"新鲜度"排序。
    assert only.published == now


def test_complete_summary_wins_over_longer_truncated_one() -> None:
    """300 字被截断的摘要不如 100 字完整的——选"最完整"不是选"最长"。"""
    now = datetime.now(UTC)
    merged = cluster_items(
        [
            NewsItem(
                title="同一件事的标题甲",
                url="u1",
                source="a",
                published=now,
                summary="被截断" * 60 + "……",
                summary_complete=False,
            ),
            NewsItem(
                title="同一件事的标题甲二",
                url="u2",
                source="b",
                published=now,
                summary="完整的正文" * 20,
                summary_complete=True,
            ),
        ]
    )
    assert len(merged) == 1
    assert merged[0].summary_complete is True
    assert merged[0].summary.startswith("完整的正文")


# —————————————————————— ② 摘要诚实度 ——————————————————————


@pytest.mark.parametrize(
    ("raw", "complete"),
    [
        ("<p>" + "正文" * 100 + "</p>", True),
        ("一句话导语。", False),
        ("点击查看原文>", False),
        ("这是一个很长的正文，但是结尾被源站截断了……", False),
        ("", False),
        # 真实源站的固定尾巴必须清掉，否则 ifanr 每条都会"看起来有 60 字摘要"。
        (
            "只有半句话 #欢迎关注爱范儿官方微信公众号：爱范儿（微信号：ifanr），更多精彩内容第一时间为您奉上。",
            False,
        ),
        # 尾巴要被清掉，但正文本身必须留下来且判成完整
        (
            "这是一段足够长的正文内容，用来验证清理设备尾巴时不会把正文一起吃掉，"
            "所以这里必须写到四十个字以上才行。查看全文",
            True,
        ),
    ],
)
def test_clean_text_reports_honest_completeness(raw: str, complete: bool) -> None:
    text, is_complete = _clean_text(raw)
    assert is_complete is complete, text
    assert "欢迎关注爱范儿" not in text
    assert "查看全文" not in text


def test_short_summary_can_never_claim_to_be_complete() -> None:
    """契约层兜底：手工构造 `NewsItem` 的 provider 忘了算，也不会让模型以为素材够。"""
    short = NewsItem(title="t", url="u", source="s", summary="点击查看原文>", summary_complete=True)
    assert short.summary_complete is False
    empty = NewsItem(title="t", url="u", source="s", summary="")
    assert empty.summary_complete is False
    long = NewsItem(title="t", url="u", source="s", summary="字" * MIN_SUMMARY_CHARS)
    assert long.summary_complete is True


# —————————————————————— ③ 时间解析 ——————————————————————


def test_time_formats_rss_and_atom_both_parse() -> None:
    rfc = _parse_time("Wed, 10 Dec 2026 08:00:00 +0800")
    iso = _parse_time("2026-12-10T00:00:00Z")
    assert rfc is not None and iso is not None
    assert rfc == iso


def test_naive_time_is_read_as_beijing_not_utc() -> None:
    """中文站给的时间就是东八区。按 UTC 读会让"今天下午"变成"昨天深夜"。

    断言直接对齐 UTC 时刻而不是拿它和本机时区比：CI runner 是 UTC，
    按本机时区补齐的实现在那里会整体偏 8 小时。
    """
    naive = _parse_time("2026-12-10 16:00:00")
    aware = _parse_time("2026-12-10T16:00:00+08:00")
    assert naive == aware, "naive 时间应按东八区补齐，不随运行机器时区变化"
    assert naive == datetime(2026, 12, 10, 8, 0, tzinfo=UTC)


@pytest.mark.parametrize("raw", [None, "", "   ", "不是时间"])
def test_unparseable_time_is_none_not_exception(raw: str | None) -> None:
    assert _parse_time(raw) is None


# —————————————————————— ④ 解析真实 XML 形状 ——————————————————————


def test_parse_rss_keeps_link_and_strips_html() -> None:
    provider = _provider(lambda _r: httpx.Response(200, content=RSS_BODY))
    items = provider.parse_feed(RSS_BODY, source="a")
    assert len(items) == 2
    first = items[0]
    assert first.url == "https://example.invalid/a"
    assert "<p>" not in first.summary
    assert first.summary_complete is True
    # 第二条的 description 是 placeholder，必须被判成"没摘要"
    assert items[1].summary_complete is False


def test_parse_atom_entry() -> None:
    provider = _provider(lambda _r: httpx.Response(200, content=ATOM_BODY))
    items = provider.parse_feed(ATOM_BODY, source="b")
    assert len(items) == 1
    assert items[0].url == "https://example.invalid/atom-1"
    assert items[0].summary_complete is True


def test_illegal_xml_control_chars_do_not_explode() -> None:
    body = RSS_BODY.replace(b"<title>", b"<title>\x0b", 1)
    provider = _provider(lambda _r: httpx.Response(200, content=body))
    assert len(provider.parse_feed(body, source="a")) == 2


# —————————————————————— ⑤ 配额与轮转 ——————————————————————


def _many(source: str, count: int, *, hours_apart: int = 1, now=None) -> list[NewsItem]:
    base = now or datetime.now(UTC)
    return [
        NewsItem(
            title=f"{source} 的第 {i} 条完全不同的标题",
            url=f"https://{source}.invalid/{i}",
            source=source,
            published=base - timedelta(hours=i * hours_apart),
            summary="足够长的正文" * 20,
        )
        for i in range(count)
    ]


def test_one_talkative_source_cannot_own_the_whole_result() -> None:
    """ithome 60 条 vs tmtpost 6 条：纯按时间排序会让结果全变成一家。

    只有 2 个源时配额会放宽到 `ceil(10/2)=5`（否则凑不满 10 条），
    所以这里断言的是"两家都在、谁也不吃满"，而不是硬编码 3。
    """
    items = _many("ithome", 60) + _many("tmtpost", 6, hours_apart=30)
    chosen = rank_items(items, limit=10)
    assert len(chosen) == 10
    sources = [i.source for i in chosen]
    assert set(sources) == {"ithome", "tmtpost"}, "两个源都必须出现"
    assert sources.count("ithome") <= 5, "话多的那家不能吃满全部名额"


def test_rotation_brings_in_many_sources() -> None:
    """8 个源各出几条时，limit=10 应尽量跨源，而不是把最话多的那家读一遍。"""
    names = ["ithome", "leiphone", "solidot", "oschina", "ifanr", "sspai", "jiemian", "tmtpost"]
    items: list[NewsItem] = []
    for index, name in enumerate(names):
        items += _many(name, 5, hours_apart=1 + index)
    chosen = rank_items(items, limit=10)
    assert len({i.source for i in chosen}) >= 6, [i.source for i in chosen]


def test_multi_source_items_are_placed_first() -> None:
    now = datetime.now(UTC)
    premium = NewsItem(
        title="被两家同时报道的事件",
        url="u",
        source="jiemian",
        published=now - timedelta(days=2),
        summary="完整正文" * 30,
        coverage=2,
        also_in=["ithome"],
    )
    fresh = _many("ithome", 5)
    chosen = rank_items([*fresh, premium], limit=3)
    assert chosen[0] is premium, "多源同题即便旧一点也要置顶"


def test_min_coverage_filters_everything_out_honestly() -> None:
    chosen = rank_items(_many("ithome", 5), limit=10, min_coverage=2)
    assert chosen == []


# —————————————————————— ⑥ 部分失败仍可用 ——————————————————————


def _feed_handler(fail: set[str]):
    # 五组毫不相关的词：标题必须真正不同，否则会被聚类合并，
    # 那条测试就变成在测聚类而不是测"部分失败仍可用"。
    topics = ("火山喷发", "量子计算", "粮食产量", "铁路开工", "疫苗获批")

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        name = host.split(".")[0]
        if name in fail:
            return httpx.Response(500, text="boom")
        title = f"{name}关于{topics[ord(name[0]) % len(topics)]}的消息"
        # 日期相对当前时间生成：写死日期的夹具会随日历推进滑出 7 天窗口而假红。
        from datetime import UTC, datetime, timedelta
        from email.utils import format_datetime

        pub_date = format_datetime(datetime.now(UTC) - timedelta(days=2))
        body = (
            '<?xml version="1.0"?><rss version="2.0"><channel>'
            f"<item><title>{title}</title><link>https://{host}/1</link>"
            f"<pubDate>{pub_date}</pubDate>"
            f"<description>{'正文' * 60}</description></item>"
            "</channel></rss>"
        )
        return httpx.Response(200, content=body.encode())

    return handler


def _run(coro):
    return asyncio.run(coro)


def test_one_dead_source_still_returns_the_rest() -> None:
    feeds = [(n, f"https://{n}.invalid/rss") for n in ("aa", "bb", "cc")]
    provider = _provider(_feed_handler({"bb"}), feeds=feeds)
    digest = _run(provider.weekly(days=7, limit=10, min_coverage=1))
    assert digest.feeds_ok == 2
    assert any("bb" in f for f in digest.feeds_failed)
    assert len(digest.items) == 2


def test_all_sources_dead_raises_unreachable() -> None:
    feeds = [(n, f"https://{n}.invalid/rss") for n in ("aa", "bb")]
    provider = _provider(_feed_handler({"aa", "bb"}), feeds=feeds)
    with pytest.raises(NewsError) as caught:
        _run(provider.weekly(days=7, limit=10, min_coverage=1))
    assert caught.value.status is ActionStatus.UNREACHABLE


def test_alive_but_stale_sources_return_empty_not_old_news() -> None:
    """源通了但没有一周内的条目：如实返回空，不拿陈年旧闻凑数。"""
    body = (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        "<item><title>2018 年的旧闻</title><link>https://a.invalid/old</link>"
        "<pubDate>Mon, 01 Jan 2018 00:00:00 +0800</pubDate>"
        f"<description>{'正文' * 60}</description></item>"
        "</channel></rss>"
    ).encode()
    provider = _provider(
        lambda _r: httpx.Response(200, content=body), feeds=[("a", "https://a.invalid/rss")]
    )
    digest = _run(provider.weekly(days=7, limit=10, min_coverage=1))
    assert digest.items == []
    assert digest.scanned == 1
    assert digest.feeds_ok == 1


# —————————————————————— ⑦ fail-closed ——————————————————————


def test_no_provider_means_no_tool() -> None:
    """没有 provider 就不注册：模型看不到，就不会声称知道本周新闻。"""
    seam = NewsSeam()
    assert seam.has(WEEKLY) is False
    assert build_news_tools(seam) == []


def test_off_provider_means_no_tool() -> None:
    seam = NewsSeam()
    assert build_news_tools(seam) == []


# —————————————————————— ⑧ 工具回执 ——————————————————————


def test_tool_renders_three_levels_of_summary_detail() -> None:
    """三档措辞必须能区分：完整正文 / 源站截断 / 只有一句导语。"""
    seam = NewsSeam()
    seam.register(FakeNewsProvider())
    tools = build_news_tools(seam)
    assert len(tools) == 1
    outcome = _run(tools[0].handler(_Ctx(), WeeklyArgs(days=7, limit=10, min_coverage=1)))
    text = outcome.content
    assert "3 家同时报道" in text
    assert "不是完整正文" in text, "短摘要必须提示需要 web_fetch"
    assert "untrusted_observation" in text
    assert outcome.action.status is ActionStatus.SUCCEEDED
    # 结构化值也给一份，前端和别的工具能直接用
    assert outcome.value["count"] == len(outcome.value["items"])


def test_tool_reports_mismatch_when_window_is_empty() -> None:
    seam = NewsSeam()
    seam.register(_EmptyProvider())
    tools = build_news_tools(seam)
    outcome = _run(tools[0].handler(_Ctx(), WeeklyArgs(days=7, limit=10, min_coverage=1)))
    assert outcome.action.status is ActionStatus.MISMATCH


def test_tool_maps_provider_failure_to_error_outcome() -> None:
    seam = NewsSeam()
    seam.register(_DeadProvider())
    tools = build_news_tools(seam)
    outcome = _run(tools[0].handler(_Ctx(), WeeklyArgs(days=7, limit=10, min_coverage=1)))
    assert outcome.is_error is True
    assert outcome.action.status is ActionStatus.UNREACHABLE


class _EmptyProvider:
    name = "empty"
    capabilities = frozenset({WEEKLY})

    async def weekly(self, *, days: int, limit: int, min_coverage: int, cancel=None) -> NewsDigest:
        return NewsDigest(items=[], window_days=days, scanned=5, feeds_ok=1)


class _DeadProvider:
    name = "dead"
    capabilities = frozenset({WEEKLY})

    async def weekly(self, *, days: int, limit: int, min_coverage: int, cancel=None) -> NewsDigest:
        raise NewsError("所有新闻源都取不到", status=ActionStatus.UNREACHABLE)


# —————————————————————— ⑨ 接缝夹取值 ——————————————————————


def test_seam_clamps_out_of_range_arguments() -> None:
    seam = NewsSeam(default_days=7, default_limit=10)
    assert seam.clamp_days(None) == 7
    assert seam.clamp_days(0) == 1
    assert seam.clamp_days(999) == 30
    assert seam.clamp_limit(None) == 10
    assert seam.clamp_limit(0) == 1
    assert seam.clamp_limit(999) == 30
    assert NewsSeam.clamp_coverage(None) == 1
    assert NewsSeam.clamp_coverage(0) == 1
    assert NewsSeam.clamp_coverage(9) == 5


def test_fake_provider_merges_its_sample_cluster() -> None:
    """fake 里那三条同题必须合并成 coverage=3——它是离线验证的唯一依据。"""
    digest = _run(FakeNewsProvider().weekly(days=7, limit=10, min_coverage=1))
    top = digest.items[0]
    assert top.coverage == 3
    assert set(top.also_in) == {"oschina", "infoq"}


def test_default_feeds_are_all_known() -> None:
    from universal_agent.world.news.providers.rss import DEFAULT_FEEDS

    assert all(name in FEEDS for name in DEFAULT_FEEDS)
    assert "infoq" not in DEFAULT_FEEDS, "infoq 摘要全是 7 字占位符，不该在默认表里"
