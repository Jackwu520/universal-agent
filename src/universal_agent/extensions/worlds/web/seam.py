"""Web 能力接缝：定义与实现分开。

抄 DSH `ctx.web` 的做法（见
`docs/architecture/research/DSH_ENGINEERING/07_能力接缝.md` §7.6）：

- **定义包自己不发网络请求**。这里只规定 `search()` / `fetch()` 两个动作；
- provider 可插拔，按**能力**选而不是按注册顺序选；
- 统一取消、错误、结果上限——工具层不认识 httpx，也不认识任何搜索 API；
- **没有 provider 就直接报错**，不静默返回空。模型看到空结果会以为"这个网站
  没有内容"，比明确说"没有这个能力"难查得多。

provider 具体怎么抓是 `extensions/worlds/web/providers/` 的事，本文件不 import 它们。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.extensions.capabilities.contracts.types import ActionStatus, ToolError
from universal_agent.extensions.worlds.web.model import WebHit, WebPage

FETCH = "fetch"
SEARCH = "search"


class WebError(Exception):
    """抓取层可归因的失败。`status` 直接决定工具回执里的 `ActionStatus`。"""

    def __init__(self, message: str, *, status: ActionStatus) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@runtime_checkable
class WebProvider(Protocol):
    """一个 web provider 声明自己支持哪些动作。

    只实现其中一种也可以：不支持的那个方法抛 `NotImplementedError`，
    但不要在 `capabilities` 里声明它。
    """

    name: str
    capabilities: frozenset[str]

    async def fetch(
        self, url: str, *, timeout_s: float, cancel: CancelToken | None = None
    ) -> WebPage: ...

    async def search(
        self, query: str, *, limit: int, cancel: CancelToken | None = None
    ) -> list[WebHit]: ...


class WebSeam:
    """provider 注册表 + 统一调用入口。

    上限在接缝处裁，而不是每个 provider 自己裁：换 provider 时"结果多大"
    这条行为不能跟着变。
    """

    def __init__(
        self,
        *,
        default_timeout_s: float = 8.0,
        max_chars: int = 8_000,
        # 下限只做防呆（1 字符），产品层面的 500 下限由 FetchArgs 的 pydantic 校验负责。
        # 两层都设 500 会让接缝把"测试里故意传 10"悄悄改成 500，行为很怪。
        min_chars: int = 1,
        hard_max_chars: int = 50_000,
    ) -> None:
        self._providers: dict[str, WebProvider] = {}
        self.default_timeout_s = default_timeout_s
        self.max_chars = max_chars
        self.min_chars = min_chars
        self.hard_max_chars = hard_max_chars

    def register(self, provider: WebProvider, *, replace: bool = False) -> WebProvider:
        if provider.name in self._providers and not replace:
            raise ValueError(f"web provider already registered: {provider.name}")
        self._providers[provider.name] = provider
        return provider

    def extend(self, providers: Sequence[WebProvider]) -> list[str]:
        return [self.register(p).name for p in providers]

    def has(self, capability: str) -> bool:
        return any(capability in p.capabilities for p in self._providers.values())

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))

    def _pick(self, capability: str) -> WebProvider:
        for provider in self._providers.values():
            if capability in provider.capabilities:
                return provider
        raise ToolError(
            f"web {capability} 不可用：没有注册支持它的 provider。已注册的："
            f"{', '.join(self.names()) or '(无)'}",
            code=ErrorCode.TOOL_FAILED,
        )

    def clamp_chars(self, value: int | None) -> int:
        if value is None:
            return self.max_chars
        return max(self.min_chars, min(int(value), self.hard_max_chars))

    def clamp_timeout(self, value: float | None) -> float:
        if value is None:
            return self.default_timeout_s
        return max(1.0, min(float(value), 30.0))

    async def fetch(
        self,
        url: str,
        *,
        max_chars: int | None = None,
        timeout_s: float | None = None,
        cancel: CancelToken | None = None,
    ) -> WebPage:
        provider = self._pick(FETCH)
        limit = self.clamp_chars(max_chars)
        page = await provider.fetch(url, timeout_s=self.clamp_timeout(timeout_s), cancel=cancel)
        if len(page.text) > limit:
            return page.model_copy(
                update={"text": page.text[:limit], "chars": limit, "truncated": True}
            )
        if page.chars != len(page.text):
            return page.model_copy(update={"chars": len(page.text)})
        return page

    async def search(
        self,
        query: str,
        *,
        limit: int = 5,
        cancel: CancelToken | None = None,
    ) -> list[WebHit]:
        provider = self._pick(SEARCH)
        count = max(1, min(int(limit), 20))
        return (await provider.search(query, limit=count, cancel=cancel))[:count]
