"""新闻世界的数据契约。

刻意不定义"文章正文"：那是 `web_fetch` 的活。这里只定义"一条要闻在**聚合视图**里
长什么样"——标题、来源、时间、摘要、以及最关键的 `coverage`（有几家同时报了）。

`coverage` 是这个世界的核心字段，不是装饰：没有付费 API 就没有"重要性"评分，
而"被多个独立来源同时报道"是目前能拿到的最强的免费信号。一条只有一家报的新闻
可能是独家，也可能是软文——把 `coverage` 交给模型，让它自己判断。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import Field, model_validator

from universal_agent.agent.intelligence.contracts.types import StrictModel

# 摘要短于这个长度就不叫"内容详情"。40 是实测档：`jiemian` 的导语 p50=16、
# `tmtpost` 22、`infoq` 的占位符 7 全在下面；`ifanr` 67、`sspai` 109 在上面。
# 放在契约层而不是 provider 里，因为 tools 层渲染时要靠它决定怎么措辞，
# 而 tools 不该 import 任何 provider。
MIN_SUMMARY_CHARS = 40

# 单条摘要的存储上限。600 会把 `ithome`/`leiphone` 的完整正文砍掉一半——
# 而完整正文正是用户要的"内容详情"。1200 约合 10 条 × 1200 字，可控。
SUMMARY_LIMIT = 1200


class NewsItem(StrictModel):
    """一条要闻（可能已合并多家来源）。

    `summary` 是 RSS 自带的摘要，已经去 HTML 标签。它经常被源站截断
    （以 `…` 结尾或只有一句话）——`summary_complete=False` 就是在说这件事。
    要全文得拿 `url` 去 `web_fetch`，这里不替它抓。
    """

    title: str
    url: str
    source: str
    published: datetime | None = None
    summary: str = ""
    summary_complete: bool = True
    # 同一事件被几家独立来源报道。1 = 只有一家。
    coverage: int = 1
    # 除主来源外还报了这件事的其它来源名，给模型看"谁也在报"。
    also_in: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _summary_must_be_substantial(self) -> NewsItem:
        """短摘要不许自称完整。

        这条校验放在契约层而不是 provider 里，因为漏判的代价全部落在模型身上：
        `summary_complete=True` 加一句 7 个字的"点击查看原文>"，模型就会以为自己的
        素材够写一段总结了。RSS provider 会算这个值，但手工构造 `NewsItem` 的
        provider（`fake`、以后的付费 API）不一定记得算——校验一次就都对了。
        """
        if self.summary and len(self.summary) < MIN_SUMMARY_CHARS:
            self.summary_complete = False
        if not self.summary:
            self.summary_complete = False
        return self


class NewsDigest(StrictModel):
    """一次聚合的结果。

    `scanned` / `matched` / `feeds_failed` 是**可信度元数据**：一个源挂了和
    "今天没有新闻"在结果上长得一样，必须让模型能区分，否则它会对着 3 条结果
    说"本周要闻如下"。
    """

    items: list[NewsItem]
    window_days: int
    # 实际取到的时间跨度。源少的站点可能只覆盖 2 天，这时 "近 7 天" 是不成立的，
    # 模型需要知道真实跨度才不会把 2 天当成一周。
    covered_from: datetime | None = None
    covered_to: datetime | None = None
    scanned: int = 0
    feeds_ok: int = 0
    feeds_failed: list[str] = Field(default_factory=list)
    provider: str = ""
