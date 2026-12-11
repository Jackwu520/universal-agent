"""假音乐播放器：只用于离线验证与演示。

它**不是**占位实现。三条硬规则：

1. 数据全是样本，且 `source` 明确写成 `fake`——工具回执里会显示出来。
   模型如果拿它当真歌推荐给用户，回执里能一眼看出是模拟的。
2. `play()` 不打开任何真实页面。它把 URL 记在 `opened_urls` 里供测试断言，
   `opened=False` + `detail` 说明这是模拟。**绝不静默返回成功**：一个假的
   "已经帮你打开了"比明确失败更能浪费用户的时间。
3. 搜索是真过滤：关键词不在样本里就返回空，不会为了让测试好看而随便返回几条。

`hash` 用假值（`fake-hash-*`），这样万一被拿去拼播放地址，拼出来的也是
一眼能看出是假的 URL，而不是某个真实但无关的歌。
"""

from __future__ import annotations

from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.extensions.worlds.music.model import NowPlaying, PlayTarget, Track
from universal_agent.extensions.worlds.music.seam import NOW_PLAYING, PLAY, SEARCH

_SAMPLES: tuple[tuple[str, str, int], ...] = (
    ("先说谎的人 (苍白的话语动感版)", "DJ阿智、DJ阿布", 214),
    ("虞美人 (DJ氛围版)", "DJ驰仔", 215),
    ("虞美人", "云菲菲", 223),
    ("孤勇者", "陈奕迅", 257),
    ("漠河舞厅", "柳爽", 275),
)


class FakeMusicProvider:
    name = "fake"
    capabilities = frozenset({NOW_PLAYING, SEARCH, PLAY})

    def __init__(self, *, current_index: int = 0) -> None:
        self._current = current_index
        self.opened_urls: list[str] = []

    def _track(self, index: int) -> Track:
        title, artist, duration = _SAMPLES[index % len(_SAMPLES)]
        return Track(
            title=title,
            artist=artist,
            duration_s=duration,
            hash=f"fake-hash-{index % len(_SAMPLES)}",
            album_id=f"fake-album-{index % len(_SAMPLES)}",
            provider=self.name,
        )

    async def now_playing(self, *, cancel: CancelToken | None = None) -> NowPlaying:
        if cancel is not None:
            cancel.raise_if_cancelled()
        track = self._track(self._current)
        return NowPlaying(
            track=track,
            raw=f"{track.artist} - {track.title} - 酷狗音乐",
            confident=True,
            source="fake",
        )

    async def search(
        self, query: str, *, limit: int, cancel: CancelToken | None = None
    ) -> list[Track]:
        if cancel is not None:
            cancel.raise_if_cancelled()
        needle = (query or "").strip().lower()
        if not needle:
            return []
        hits = [
            self._track(index)
            for index in range(len(_SAMPLES))
            if needle in _SAMPLES[index][0].lower() or needle in _SAMPLES[index][1].lower()
        ]
        return hits[: max(1, limit)]

    async def play(
        self,
        track: Track | None,
        *,
        query: str | None = None,
        cancel: CancelToken | None = None,
    ) -> PlayTarget:
        if cancel is not None:
            cancel.raise_if_cancelled()
        target = track or self._track(self._current)
        url = f"https://example.invalid/fake-song#{target.hash or ''}"
        self.opened_urls.append(url)
        return PlayTarget(
            url=url,
            opened=False,
            mode="fake",
            detail="假播放器：地址只记录不打开，真实浏览器没有被唤起",
        )
