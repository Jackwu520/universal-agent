"""音乐世界的数据契约。

刻意只定义"一首歌"和"此刻在放什么"，不定义播放队列 / 歌单 / 播放进度：
M0 要回答的只有两件事——现在这首是谁的歌、我要找的那首能不能定位到。

`hash` 是酷狗内部的歌曲指纹，不是我们的字段。它出现在这里是因为**没有它就无法
点播**：搜索接口返回它，歌曲页 URL 由它拼出来。把它当不透明字符串处理，不解析、
不推断格式；换一个音乐服务时这个字段换个名字即可，模型侧永远只看到歌名。
"""

from __future__ import annotations

from universal_agent.agent.intelligence.contracts.types import StrictModel


class Track(StrictModel):
    """一首可被定位的歌。

    `title` 保留服务端原样，包括 `《》` 与 `(DJ氛围版)` 这类后缀：搜索接口返回的
    `SongName` 经常是"翻唱者的合辑名"（实测 `DJ驰仔《虞美人 (DJ氛围版)》`），
    我们清洗掉它就等于替用户猜。猜错的代价是点开一首错的歌。
    """

    title: str
    artist: str = ""
    duration_s: int | None = None
    # 服务端歌曲指纹。`None` 表示"只是搜到了，还点不了"——不假装能播。
    hash: str | None = None
    album_id: str | None = None
    provider: str

    @property
    def label(self) -> str:
        """给人看的一行：`歌手 - 歌名`，缺歌手时只有歌名。"""
        return f"{self.artist} - {self.title}" if self.artist else self.title

    def query(self) -> str:
        """拿去搜索的关键词。歌手在前，命中率比只搜歌名高得多。"""
        return self.label


class NowPlaying(StrictModel):
    """此刻在放什么。

    `raw` 与 `confident` 不是调试字段，是**给模型看的不确定性**：标题是跑马灯，
    拼接处可能丢字符（实测见 `providers/kugou.py` 的说明）。宁可让模型看到
    "原文是这样、我读得不太确定"，也不要给它一个看着很确定的错歌名——它会拿
    这个错歌名去推荐一圈，用户最后听到的全是不相关的歌。
    """

    track: Track | None = None
    raw: str = ""
    confident: bool = True
    # 数据从哪来：`window-title` / `media-session` / `fake`。
    # 不同来源的可信度不一样，模型需要知道自己在读什么。
    source: str = ""
    # 播没播无法从标题判断（暂停时标题不变），所以不提供 `playing` 字段。
    # 缺一个字段比给一个恒为 true 的字段好。


class PlayTarget(StrictModel):
    """一次"去播放"的结果。

    `opened=False` 且 `url` 有值，意思是"地址拼好了但没替你打开"——那是
    用户机器上没浏览器、或者被策略拦住。两种情况都如实说，不冒充成功。
    """

    url: str
    opened: bool
    # `song-page`：直链到歌曲页；`search-page`：只到搜索结果，需要用户点一下。
    mode: str
    detail: str = ""
