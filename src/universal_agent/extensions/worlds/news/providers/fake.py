"""假新闻源：离线验证与演示用。

规则与 `extensions/worlds/music/providers/fake.py` 一致：数据是样本、`provider` 明确写 `fake`、
不假装抓到真东西。这里额外保证两件事，因为测试要靠它锁行为：

1. **样本里有一组同题三条**（不同源、不同措辞）——用来验证聚类真的会合并；
2. 有一条 **没有时间戳**、一条 **摘要是截断的**——这两个边界在真实源里天天出现。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.extensions.worlds.news.model import NewsDigest, NewsItem
from universal_agent.extensions.worlds.news.providers.rss import cluster_items, rank_items
from universal_agent.extensions.worlds.news.seam import WEEKLY


def _at(days_ago: float) -> datetime:
    return datetime.now(UTC) - timedelta(days=days_ago)


class FakeNewsProvider:
    name = "fake"
    capabilities = frozenset({WEEKLY})

    async def weekly(
        self,
        *,
        days: int,
        limit: int,
        min_coverage: int,
        cancel: CancelToken | None = None,
    ) -> NewsDigest:
        if cancel is not None:
            cancel.raise_if_cancelled()

        items: list[NewsItem] = [
            # 同题三条：聚类后应合并成 coverage=3 的一条
            NewsItem(
                title="某国产大模型发布新版本，上下文提升到 1M",
                url="https://example.invalid/news/model-1m",
                source="solidot",
                published=_at(0.2),
                summary="该团队称新版本在长文本任务上有明显提升，具体评测数据尚未公开。",
            ),
            NewsItem(
                title="国产大模型新版本上下文提升到 1M",
                url="https://example.invalid/news/model-1m-2",
                source="oschina",
                published=_at(0.3),
                summary="长上下文成为今年模型竞争的焦点之一。",
            ),
            NewsItem(
                title="某国产大模型发布新版本 上下文提升至 1M",
                url="https://example.invalid/news/model-1m-3",
                source="infoq",
                published=_at(0.4),
                summary="官方博客给出了部分基准测试结果。",
            ),
            # 单源、摘要被截断
            NewsItem(
                title="某手机厂商调整线下渠道策略",
                url="https://example.invalid/news/channel",
                source="jiemian",
                published=_at(1.5),
                summary="据接近公司的人士透露，本轮调整涉及……",
                summary_complete=False,
            ),
            # 摘要只有占位符：真实源（infoq）就是这样，撑不起"内容详情"
            NewsItem(
                title="某地发布数据跨境流动管理细则，明年一季度施行",
                url="https://example.invalid/news/data-flow",
                source="infoq",
                published=_at(0.9),
                summary="点击查看原文>",
                summary_complete=False,
            ),
            # 没有时间戳：真实源里常见，排序要排到最后
            NewsItem(
                title="开源社区讨论新的许可证方案",
                url="https://example.invalid/news/license",
                source="sspai",
                summary="讨论集中在商用场景的边界上。",
            ),
        ]

        kept = [
            i
            for i in items
            if i.published is None or i.published >= datetime.now(UTC) - timedelta(days=days)
        ]
        # 排序与配额必须和 rss provider 走同一套，否则 fake 验证过的行为不代表真机。
        selected = rank_items(cluster_items(kept), limit=limit, min_coverage=min_coverage)
        stamps = [i.published for i in kept if i.published]
        return NewsDigest(
            items=selected,
            window_days=days,
            covered_from=min(stamps) if stamps else None,
            covered_to=max(stamps) if stamps else None,
            scanned=len(items),
            feeds_ok=6,
            feeds_failed=[],
            provider=self.name,
        )
