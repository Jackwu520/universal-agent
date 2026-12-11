"""新闻世界：聚合最近 N 天的要闻，多源同题置顶、时间序为主、每源配额。

为什么不塞进 `extensions/worlds/web`：web 是**通用抓取**（给一个 URL 返回正文），
news 是**领域聚合**（给一个时间窗口返回一组已排序、已去重、已合并的条目）。
两者的输入、输出、失败语义都不一样：web_fetch 一个 URL 失败就是失败；
news 八个源挂两个仍然应该给出其余六个的结果，并把挂掉的源写在回执里。
把这种"部分失败仍可用"的逻辑塞进通用抓取，web 会变得既不像抓取也不像聚合。

为什么不放在 `extensions/capabilities/tools/definitions/`：它有自己的状态（源列表、聚类阈值）和默认风险档位，
正是 `extensions/worlds/__init__.py` 说的"操作什么系统、状态归谁管"。接第二个源实现
（比如付费 API）时只换 provider。
"""

from universal_agent.extensions.worlds.news.model import (
    MIN_SUMMARY_CHARS,
    SUMMARY_LIMIT,
    NewsDigest,
    NewsItem,
)
from universal_agent.extensions.worlds.news.seam import (
    MAX_DAYS,
    MAX_LIMIT,
    WEEKLY,
    NewsError,
    NewsProvider,
    NewsSeam,
)
from universal_agent.extensions.worlds.news.tools import build_news_tools

__all__ = [
    "MAX_DAYS",
    "MAX_LIMIT",
    "MIN_SUMMARY_CHARS",
    "SUMMARY_LIMIT",
    "WEEKLY",
    "NewsDigest",
    "NewsError",
    "NewsItem",
    "NewsProvider",
    "NewsSeam",
    "build_news_tools",
]
