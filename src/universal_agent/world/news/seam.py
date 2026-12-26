"""新闻能力接缝：定义与实现分开。

只有**一个**动作 `weekly()`，这与 web/music 的多动作不同，也不该硬凑：

- 它没有"读一篇文章"的动作——那是 `web_fetch` 已有的能力，重复实现一遍只会让
  模型在两套几乎一样的东西之间随机挑（这个项目已经在 `mobile` 与 `pinky` 上吃过一次亏）。
- 它没有 `search()`——"按关键词搜新闻"不是用户要的，"最近一周发生了什么"才是。
  少一个动作，模型就少一个选错的机会。

上限在接缝处裁：天数、条数、最小覆盖度都夹到一个合理区间。provider 换掉时
"什么叫一周""最多几条"这些行为不能跟着变。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from universal_agent.kernel.cancel import CancelToken
from universal_agent.world.news.model import NewsDigest
from universal_agent.world.seam_base import (
    ProviderRegistry,
    SeamError,
    clamp_int,
)

WEEKLY = "weekly"

# 超过 30 天就不叫"最近"了，而且几乎没有 RSS 能回溯那么久——
# 放更宽的参数只会让工具悄悄返回 3 条还声称覆盖一个月。
MAX_DAYS = 30
MAX_LIMIT = 30


class NewsError(SeamError):
    """聚合层可归因的失败。`status` 决定工具回执里的 `ActionStatus`。"""


@runtime_checkable
class NewsProvider(Protocol):
    name: str
    capabilities: frozenset[str]

    async def weekly(
        self,
        *,
        days: int,
        limit: int,
        min_coverage: int,
        cancel: CancelToken | None = None,
    ) -> NewsDigest: ...


class NewsSeam(ProviderRegistry[NewsProvider]):
    _domain = "news"

    def __init__(self, *, default_days: int = 7, default_limit: int = 10) -> None:
        super().__init__()
        self.default_days = default_days
        self.default_limit = default_limit

    def clamp_days(self, value: int | None) -> int:
        return clamp_int(value, default=self.default_days, lo=1, hi=MAX_DAYS)

    def clamp_limit(self, value: int | None) -> int:
        return clamp_int(value, default=self.default_limit, lo=1, hi=MAX_LIMIT)

    @staticmethod
    def clamp_coverage(value: int | None) -> int:
        return clamp_int(value, default=1, lo=1, hi=5)

    async def weekly(
        self,
        *,
        days: int | None = None,
        limit: int | None = None,
        min_coverage: int | None = None,
        cancel: CancelToken | None = None,
    ) -> NewsDigest:
        return await self._pick(WEEKLY).weekly(
            days=self.clamp_days(days),
            limit=self.clamp_limit(limit),
            min_coverage=self.clamp_coverage(min_coverage),
            cancel=cancel,
        )
