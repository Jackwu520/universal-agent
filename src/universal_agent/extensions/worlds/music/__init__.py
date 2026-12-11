"""音乐世界：M0 = 读当前曲目 + 搜歌 + 把用户送到能播的页面。

为什么它是一个 world 而不是几个内置工具（与 `extensions/worlds/__init__.py` 的三条规则一致）：

- 它有**状态归属**：谁在放、放到哪首、播放器窗口长什么样，都是"音乐"这件事的；
- 它有**默认风险档位**：搜歌是只读，点播要拉起外部程序；
- 它有**可换的实现**：`KuGou` / `Fake`，按能力选，不是按注册顺序选。

放在 `extensions/capabilities/tools/definitions/` 里会是这三个问题的反面：一个跑马灯解析、一个 HTTP 解析、
一次浏览器唤起挤在同一个平铺目录里，接第二个音乐服务时立刻变成杂物间。

不进 agent 内部：agent 不认识 `Track`、不认识酷狗、也不认识"标题是跑马灯"。
它只看到一个叫 `music` 的工具组。这是"agent 是一个圆，处理接在外面"的具体落点。
"""

from universal_agent.extensions.worlds.music.model import NowPlaying, PlayTarget, Track
from universal_agent.extensions.worlds.music.seam import (
    ALL_CAPABILITIES,
    NOW_PLAYING,
    PLAY,
    SEARCH,
    MusicError,
    MusicProvider,
    MusicSeam,
)
from universal_agent.extensions.worlds.music.tools import build_music_tools

__all__ = [
    "ALL_CAPABILITIES",
    "NOW_PLAYING",
    "PLAY",
    "SEARCH",
    "MusicError",
    "MusicProvider",
    "MusicSeam",
    "NowPlaying",
    "PlayTarget",
    "Track",
    "build_music_tools",
]
