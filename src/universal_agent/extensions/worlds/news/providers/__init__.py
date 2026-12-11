"""可插拔的新闻 provider。定义包（seam.py）不 import 这里。"""

from universal_agent.extensions.worlds.news.providers.fake import FakeNewsProvider
from universal_agent.extensions.worlds.news.providers.rss import (
    CLUSTER_THRESHOLD,
    CLUSTER_TIME_WINDOW,
    DEFAULT_FEEDS,
    FEEDS,
    RssNewsProvider,
    cluster_items,
    rank_items,
    similarity,
)

__all__ = [
    "CLUSTER_THRESHOLD",
    "CLUSTER_TIME_WINDOW",
    "DEFAULT_FEEDS",
    "FEEDS",
    "FakeNewsProvider",
    "RssNewsProvider",
    "cluster_items",
    "rank_items",
    "similarity",
]
