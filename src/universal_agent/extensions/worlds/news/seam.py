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

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.extensions.capabilities.contracts.types import ActionStatus, ToolError
from universal_agent.extensions.worlds.news.model import NewsDigest

WEEKLY = "weekly"

# 超过 30 天就不叫"最近"了，而且几乎没有 RSS 能回溯那么久——
# 放更宽的参数只会让工具悄悄返回 3 条还声称覆盖一个月。
MAX_DAYS = 30
MAX_LIMIT = 30


class NewsError(Exception):
    """聚合层可归因的失败。`status` 决定工具回执里的 `ActionStatus`。"""

    def __init__(self, message: str, *, status: ActionStatus) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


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


class NewsSeam:
    def __init__(self, *, default_days: int = 7, default_limit: int = 10) -> None:
        self._providers: dict[str, NewsProvider] = {}
        self.default_days = default_days
        self.default_limit = default_limit

    def register(self, provider: NewsProvider, *, replace: bool = False) -> NewsProvider:
        if provider.name in self._providers and not replace:
            raise ValueError(f"news provider already registered: {provider.name}")
        self._providers[provider.name] = provider
        return provider

    def extend(self, providers: Sequence[NewsProvider]) -> list[str]:
        return [self.register(p).name for p in providers]

    def has(self, capability: str) -> bool:
        return any(capability in p.capabilities for p in self._providers.values())

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))

    def _pick(self, capability: str) -> NewsProvider:
        for provider in self._providers.values():
            if capability in provider.capabilities:
                return provider
        raise ToolError(
            f"news {capability} 不可用：没有注册支持它的 provider。已注册的："
            f"{', '.join(self.names()) or '(无)'}",
            code=ErrorCode.TOOL_FAILED,
        )

    def clamp_days(self, value: int | None) -> int:
        if value is None:
            return self.default_days
        return max(1, min(int(value), MAX_DAYS))

    def clamp_limit(self, value: int | None) -> int:
        if value is None:
            return self.default_limit
        return max(1, min(int(value), MAX_LIMIT))

    @staticmethod
    def clamp_coverage(value: int | None) -> int:
        if value is None:
            return 1
        return max(1, min(int(value), 5))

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
