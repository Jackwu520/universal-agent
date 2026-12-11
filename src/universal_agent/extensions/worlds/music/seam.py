"""音乐能力接缝：定义与实现分开。

与 web 世界（`extensions/worlds/web/seam.py`）同一个形状，理由也一样：定义包不发请求，
provider 按**能力**选而不是按注册顺序选，没有 provider 就明确报错而不是返回空。

和 web 的区别在动作数量与语义：

- `now_playing()` **没有参数**。它回答"这台机器现在在放什么"，不是"某平台在放什么"。
- `play()` 接受的是一个已定位的 `Track`，或者一个搜索词——**不接受坐标、不接受
  窗口句柄**。这条约束是刻意的：一旦允许传坐标，世界就会退化成"模拟人点屏幕"，
  换一个音乐软件就得重写整套逻辑。
- 三个动作共享一个"当前播放器"概念，所以它们必须在同一个 provider 里。
  拆成三个 provider 的话，`search` 拿到的 `hash` 可能来自另一个服务，
  拼出来的播放地址是错的。

provider 具体怎么做是 `extensions/worlds/music/providers/` 的事，本文件不 import 它们。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.extensions.capabilities.contracts.types import ActionStatus, ToolError
from universal_agent.extensions.worlds.music.model import NowPlaying, PlayTarget, Track

NOW_PLAYING = "now_playing"
SEARCH = "search"
PLAY = "play"

ALL_CAPABILITIES = frozenset({NOW_PLAYING, SEARCH, PLAY})


class MusicError(Exception):
    """播放器层可归因的失败。`status` 直接决定工具回执里的 `ActionStatus`。"""

    def __init__(self, message: str, *, status: ActionStatus) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@runtime_checkable
class MusicProvider(Protocol):
    """一个音乐 provider 声明自己支持哪些动作。

    只实现其中一种也可以：不支持的方法抛 `NotImplementedError`，但不要在
    `capabilities` 里声明它——声明了却抛异常，模型会以为"这个能力坏了"。
    """

    name: str
    capabilities: frozenset[str]

    async def now_playing(self, *, cancel: CancelToken | None = None) -> NowPlaying: ...

    async def search(
        self, query: str, *, limit: int, cancel: CancelToken | None = None
    ) -> list[Track]: ...

    async def play(
        self,
        track: Track | None,
        *,
        query: str | None = None,
        cancel: CancelToken | None = None,
    ) -> PlayTarget: ...


class MusicSeam:
    """provider 注册表 + 统一调用入口。

    结果条数在接缝处裁，而不是每个 provider 自己裁：换 provider 时"返回几条"
    这条行为不能跟着变。
    """

    def __init__(self, *, default_limit: int = 5, hard_max_limit: int = 20) -> None:
        self._providers: dict[str, MusicProvider] = {}
        self.default_limit = default_limit
        self.hard_max_limit = hard_max_limit

    def register(self, provider: MusicProvider, *, replace: bool = False) -> MusicProvider:
        if provider.name in self._providers and not replace:
            raise ValueError(f"music provider already registered: {provider.name}")
        self._providers[provider.name] = provider
        return provider

    def extend(self, providers: Sequence[MusicProvider]) -> list[str]:
        return [self.register(p).name for p in providers]

    def has(self, capability: str) -> bool:
        return any(capability in p.capabilities for p in self._providers.values())

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))

    def _pick(self, capability: str) -> MusicProvider:
        for provider in self._providers.values():
            if capability in provider.capabilities:
                return provider
        raise ToolError(
            f"music {capability} 不可用：没有注册支持它的 provider。已注册的："
            f"{', '.join(self.names()) or '(无)'}",
            code=ErrorCode.TOOL_FAILED,
        )

    def clamp_limit(self, value: int | None) -> int:
        if value is None:
            return self.default_limit
        return max(1, min(int(value), self.hard_max_limit))

    async def now_playing(self, *, cancel: CancelToken | None = None) -> NowPlaying:
        return await self._pick(NOW_PLAYING).now_playing(cancel=cancel)

    async def search(
        self,
        query: str,
        *,
        limit: int | None = None,
        cancel: CancelToken | None = None,
    ) -> list[Track]:
        count = self.clamp_limit(limit)
        return (await self._pick(SEARCH).search(query, limit=count, cancel=cancel))[:count]

    async def play(
        self,
        track: Track | None,
        *,
        query: str | None = None,
        cancel: CancelToken | None = None,
    ) -> PlayTarget:
        if track is None and not (query or "").strip():
            # 两个都没给就没法定位。在这里拦掉，别让 provider 各自实现一遍同样的判断。
            raise MusicError(
                "要么给一首已搜到的歌，要么给一个搜索词，不能两个都空",
                status=ActionStatus.FAILED,
            )
        return await self._pick(PLAY).play(track, query=query, cancel=cancel)
