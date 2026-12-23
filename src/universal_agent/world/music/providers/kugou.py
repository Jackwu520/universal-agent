"""酷狗 provider：读当前曲目、搜歌、把用户送到能播的页面。

三段能力的来路不一样，可信度也不一样，所以分开写。

## ① 当前曲目：窗口标题是环形跑马灯

酷狗主窗口标题**不是"从头显示、超出截断"，而是逐字旋转的环**——每秒移一位，
并且首尾相接。实测同一个标题（《琵琶曲》，全长 27 字）连着 6 秒：

```text
[0]  - 酷狗音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版)
[1] - 酷狗音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版)
[2]  酷狗音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版) -
[3] 酷狗音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版) -
[4] (主窗口标题短暂为空)
[5] 音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版) - 酷狗
```

两条由此而来、并且都写成了测试的结论：

1. **`find(anchor)` 会漏掉约 1/4 的相位**。[2][3][5] 里 ` - 酷狗音乐` 被切在
   边界上，完整锚点根本不存在。所以 `unmarquee()` 把标题当环：**双写一遍再找
   锚点**，环上存在的片段在双写串里必定完整出现，找到后按环形取一整圈。
   第一版没这么做，实测在真实机器上直接失败（读出来的"当前歌曲"是「桌面歌词」）。
2. **有辅助窗口冒充主窗口**。「桌面歌词」是常驻窗口，标题固定是
   `桌面歌词 - 酷狗音乐`，它同样带锚点。切歌的一瞬间主窗口标题会空掉，这时
   不加过滤就会把「桌面歌词」当成正在播放的歌。`_AUXILIARY` 就是干这个的。

这一路都不需要额外依赖（24 行 ctypes）。为什么不上 Windows 媒体会话（SMTC）
拿结构化数据：那要装 `winrt`，为了一个歌名给整个项目加一个只在 Windows 上可用的
二进制依赖不划算。等哪天真的需要"播放进度 / 播放状态"再上 SMTC，那时它才值这个钱。

## ② 搜歌：走网页接口，不开浏览器

`songsearch.kugou.com/song_search_v2` 直接返回 JSON（实测 200）：

```json
{"SongName": "虞美人", "SingerName": "云菲菲",
 "FileHash": "7E8956ADED42C6A535F92EC526D1834B", "AlbumID": "586601", "Duration": 223}
```

这一步是纯 HTTP，比开浏览器点鼠标快两个数量级，也不会因为页面改版就崩。
业界管这叫 interface lifting：用软件自己的接口，而不是模拟人去点。

**不用 `mobilecdn.kugou.com`**：它在这个网络环境下证书主机名不匹配
（`SSL: CERTIFICATE_VERIFY_FAILED`，实测），不能为了它关掉证书校验。

## ③ 播放：这一版**只把用户送到页面**

媒体键只能上一首/下一首，播不了"指定的那一首"。真正的点播有三条路，这一版
选的是最保守的一条（用户 2026-12 明确选择）：

1. **网页兜底（当前实现）**：`hash` 已知时直链歌曲页，否则打开搜索结果页。
   100% 能落地，但不算全自动——最后一下要点。
2. 深链 `kugou://`：`HKLM\\SOFTWARE\\Classes\\kugou` 已注册（verb=open，
   `KuGou.exe "%1"`），但 URL 语法没文档，需要试探。
3. 驱动客户端 UI：酷狗是 CEF 架构（`libcef.dll`），没开
   `--remote-debugging-port`，7000 端口接受连接但不响应 HTTP（不是 CDP）。

想升级只需换 `play()` 这一个方法，`seam` 和工具层不用动——这就是分层的目的。
"""

from __future__ import annotations

import asyncio
import os
import sys
import webbrowser
from collections.abc import Callable
from urllib.parse import quote

import httpx

from universal_agent.kernel.cancel import CancelToken
from universal_agent.tool.types import ActionStatus
from universal_agent.world.music.model import (
    NowPlaying,
    PlayTarget,
    Track,
)
from universal_agent.world.music.seam import (
    NOW_PLAYING,
    PLAY,
    SEARCH,
    MusicError,
)

# 主窗口标题的固定分隔片段。用它当锚点比猜"第几个短横线"稳得多：
# 歌名里本身就可能带 ` - `，而 ` - 酷狗音乐` 是酷狗自己拼上去的尾巴。
ANCHOR = " - 酷狗音乐"

SEARCH_ENDPOINT = "https://songsearch.kugou.com/song_search_v2"
SONG_PAGE = "https://www.kugou.com/song/#hash={hash}"
SEARCH_PAGE = "https://www.kugou.com/yy/html/search.html#searchType=song&searchKeyWord={query}"

# 跑马灯换相位的等待。400ms 足够滚过一个字，又不至于让"现在在放什么"这种
# 本该瞬时返回的调用变得拖沓。
RESAMPLE_DELAY_S = 0.4

_BRACKETS = (("(", ")"), ("（", "）"), ("《", "》"), ("[", "]"))

# 抽成常量而不是每次比较 `sys.platform`：mypy 会对字面量比较做**平台收窄**，
# 在那台机器上判成"非 Windows 分支不可达"（warn_unreachable），而这条分支正是
# 给别的平台留的。用一个变量绕开收窄，也顺便让"是不是 Windows"只写一次。
_IS_WINDOWS = sys.platform == "win32"

# 酷狗有好几个顶层窗口的标题都带 ` - 酷狗音乐`。「桌面歌词」是常驻的固定标题，
# 内容永远不是当前曲目——实测它和主窗口同时存在，而主窗口在切歌的一瞬间标题会空掉，
# 这时如果不排除辅助窗口，读到的"当前歌曲"就是「桌面歌词」四个字。
_AUXILIARY = frozenset({"桌面歌词", "歌词", "酷狗音乐", "酷狗"})


def _balanced(text: str) -> bool:
    """括号是否配平。窗口比标题窄时切掉的字几乎总是落在末尾，那里常在括号附近。"""
    return all(text.count(left) == text.count(right) for left, right in _BRACKETS)


def _has_artist(merged: str) -> bool:
    """还原出来的一行里有没有 ` - `。酷狗自己拼的格式永远是 `歌手 - 歌名`。"""
    return " - " in merged.strip()


def _has_anchor(text: str, *, anchor: str = ANCHOR) -> bool:
    """环上是否含锚点。

    不能只用 `anchor in text`：锚点被切在边界上时它不在**某一相位**里，
    但在环上依然存在。双写一遍再找，两种情形一起覆盖。
    """
    return anchor in text + text


def unmarquee(raw: str, *, anchor: str = ANCHOR) -> tuple[str, bool]:
    """把逐字旋转的标题还原成完整一行。返回 `(还原结果, 是否完整)`。

    酷狗主窗口标题不是"从头显示、超出截断"，而是**每秒移动一位的环形窗口**。
    实测一个 27 字的标题在 6 秒内是这样滚的（`||` 前是辅助窗口，见 `_AUXILIARY`）：

    ```text
    [0]  - 酷狗音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版)
    [1] - 酷狗音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版)
    [2]  酷狗音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版) -
    [3] 酷狗音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版) -
    [5] 音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版) - 酷狗
    ```

    注意 [2][3][5]：锚点被切在边界上，`find(anchor)` 直接找不到。**这是常态**
    （约 1/4 的时间），不是偶发——按"找不到就报错"写，调用会莫名失败。

    所以这里把标题当**环**：把它双写一遍再找锚点，环上存在的片段在双写串里
    一定完整出现。找到后从锚点之后按环形取一整圈，就是这个窗口能给出的完整一行。

    局限：如果窗口宽度小于标题全长，这一圈本来就不完整（末尾会少字）。
    这种情况靠"切不出歌手"来暴露，由调用方降级为 `confident=False`。
    """
    text = raw
    if not text.strip():
        return "", False
    doubled = text + text
    idx = doubled.find(anchor)
    if idx < 0:
        # 连环上都没有锚点：这不是播放器主窗口的标题，原样交出去并标记不可信。
        return text.strip(), False
    start = (idx + len(anchor)) % len(text)
    linear = "".join(text[(start + step) % len(text)] for step in range(len(text)))
    # 环形走完一圈会正好回到锚点前，所以尾巴上还挂着同一个锚点。削掉它，
    # 剩下的才是 `歌手 - 歌名`。
    if linear.endswith(anchor):
        linear = linear[: -len(anchor)]
    linear = linear.strip()
    return linear, _balanced(linear)


def parse_track(merged: str, *, provider: str) -> Track | None:
    """从还原后的一行里切出歌手与歌名。

    只按**第一个** ` - ` 切：酷狗自己拼的格式是 `歌手 - 歌名`，歌名里再出现
    ` - ` 的部分属于歌名。
    """
    text = merged.strip()
    if not text:
        return None
    artist, sep, title = text.partition(" - ")
    if not sep:
        return Track(title=text, provider=provider)
    return Track(title=title.strip(), artist=artist.strip(), provider=provider)


def window_titles(*, needle: str = "酷狗") -> list[str]:
    """枚举顶层窗口标题，只留像播放器主窗口的那些。

    不用 `IsWindowVisible` 过滤：酷狗最小化到托盘时主窗口仍然可见（WS_VISIBLE），
    但隐藏的辅助窗口标题里不会有 ` - 酷狗音乐`。用**锚点**筛比用可见性筛准。
    """
    if not _IS_WINDOWS:
        return []
    import ctypes
    import ctypes.wintypes as wt

    # Win32 专属入口用 getattr 取：非 Windows 平台的类型桩里没有 windll / WINFUNCTYPE。
    windll = getattr(ctypes, "windll", None)
    winfunctype = getattr(ctypes, "WINFUNCTYPE", None)
    if windll is None or not callable(winfunctype):
        return []
    user32 = windll.user32
    found: list[str] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        length = user32.GetWindowTextLengthW(hwnd)
        if length:
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            text = buffer.value
            if needle in text:
                found.append(text)
        return True

    enum_proc = winfunctype(ctypes.c_bool, wt.HWND, wt.LPARAM)(_callback)
    user32.EnumWindows(enum_proc, 0)
    return found


def _startfile(url: str) -> tuple[bool, str]:
    """交给系统默认浏览器打开。返回 `(是否成功, 失败原因)`。"""
    try:
        if _IS_WINDOWS:
            startfile = getattr(
                os, "startfile", None
            )  # 只有 Windows 才有；打开 URL，不是执行任意命令
            if startfile is None:
                return False, "当前系统没有 os.startfile"
            startfile(url)
            return True, ""
        opened = webbrowser.open(url)
        return opened, "" if opened else "系统没有可用的浏览器"
    except OSError as exc:
        return False, f"打不开浏览器：{exc}"


class KuGouProvider:
    """name 是 `kugou`：多个音乐 provider 并存时按能力选，不是按注册顺序选。"""

    name = "kugou"
    capabilities = frozenset({NOW_PLAYING, SEARCH, PLAY})

    def __init__(
        self,
        *,
        user_agent: str,
        transport: httpx.AsyncBaseTransport | None = None,
        title_reader: Callable[[], list[str]] | None = None,
        opener: Callable[[str], tuple[bool, str]] | None = None,
        resample_delay_s: float = RESAMPLE_DELAY_S,
    ) -> None:
        self.user_agent = user_agent
        # 三个注入点，全部为了离线测试：不 ptrace 窗口、不出网、不弹浏览器。
        self._transport = transport
        self._title_reader = title_reader or window_titles
        self._opener = opener or _startfile
        self._resample_delay_s = resample_delay_s

    # —————————————————————— ① 当前曲目 ——————————————————————

    def _read_once(self) -> tuple[str, bool, str]:
        """读一次标题并还原，返回 `(还原结果, 是否完整, 原始标题)`。

        一次读数只调一次 `EnumWindows`：这个函数的调用方会在结果不可用时重读，
        如果里面再读一遍，重试一次就变成四次枚举。
        """
        best_title = ""
        best_merged = ""
        best_complete = False
        for title in self._title_reader():
            # 环上都没有锚点的窗口不是酷狗主窗口（记事本、资源管理器……），跳过。
            if not _has_anchor(title):
                continue
            merged, complete = unmarquee(title)
            # 辅助窗口（桌面歌词等）的还原结果是个固定词，不是歌名，直接丢掉。
            if not merged or merged in _AUXILIARY:
                continue
            # 有歌手的优先：`歌手 - 歌名` 比只剩歌名的那条可信得多。同档取最长的，
            # 因为窗口越宽、切掉的字符越少。
            better = (bool(_has_artist(merged)), len(title)) > (
                bool(_has_artist(best_merged)),
                len(best_title),
            )
            if better:
                best_title, best_merged, best_complete = title, merged, complete
        return best_merged, best_complete, best_title

    async def now_playing(self, *, cancel: CancelToken | None = None) -> NowPlaying:
        if cancel is not None:
            cancel.raise_if_cancelled()

        merged, complete, raw = await asyncio.to_thread(self._read_once)
        if not (complete and _has_artist(merged)):
            # 两种不可用都值得再读一次，而且成因不同：
            # - 切歌的一瞬间主窗口标题会空掉（只剩辅助窗口）；
            # - 环形标题的窗口偶尔比标题短，切出来缺字。
            # 跑马灯每秒移一位，400ms 后通常还停在同一相位，所以只重试一次、
            # 不无限等——宁可交出"不太确定"，也不要让一次读歌名卡三秒。
            await asyncio.sleep(self._resample_delay_s)
            if cancel is not None:
                cancel.raise_if_cancelled()
            retry_merged, retry_complete, retry_raw = await asyncio.to_thread(self._read_once)
            if (retry_complete and _has_artist(retry_merged)) or not raw:
                merged, complete, raw = retry_merged, retry_complete, retry_raw

        if cancel is not None:
            cancel.raise_if_cancelled()

        if not raw:
            raise MusicError(
                "没找到酷狗播放器窗口：它可能没启动，或标题里没有「- 酷狗音乐」。"
                "先打开酷狗客户端再试，不要凭空编一首歌。",
                status=ActionStatus.UNREACHABLE,
            )

        track = parse_track(merged, provider=self.name)
        return NowPlaying(
            track=track,
            raw=raw,
            # 括号配平还不够：整条标题被截断时（实测出现过 `着一个人 (说唱版)`
            # 这种只剩歌名的），配平检查会误判成"完整"。切不出歌手是更可靠的
            # 截断信号——酷狗自己拼的格式永远是 `歌手 - 歌名`。
            confident=complete and track is not None and bool(track.artist),
            source="window-title",
        )

    # —————————————————————— ② 搜歌 ——————————————————————

    async def search(
        self, query: str, *, limit: int, cancel: CancelToken | None = None
    ) -> list[Track]:
        text = (query or "").strip()
        if not text:
            raise MusicError("搜索词是空的", status=ActionStatus.FAILED)
        if cancel is not None:
            cancel.raise_if_cancelled()

        params = {"keyword": text, "page": "1", "pagesize": str(max(1, limit))}
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(8.0, connect=5.0),
                follow_redirects=True,
                transport=self._transport,
                headers={"User-Agent": self.user_agent, "Accept-Language": "zh-CN,zh;q=0.9"},
            ) as client:
                response = await client.get(SEARCH_ENDPOINT, params=params)
        except httpx.TimeoutException as exc:
            raise MusicError("搜索超时（8s）", status=ActionStatus.TIMEOUT) from exc
        except httpx.HTTPError as exc:
            raise MusicError(
                f"搜索请求失败：{exc.__class__.__name__}: {str(exc)[:200]}",
                status=ActionStatus.UNREACHABLE,
            ) from exc

        if response.status_code != 200:
            raise MusicError(
                f"搜索接口返回 HTTP {response.status_code}", status=ActionStatus.FAILED
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise MusicError(
                "搜索接口返回的不是 JSON：接口可能改版了", status=ActionStatus.FAILED
            ) from exc

        # 酷狗用 `status: 1` 表示成功，而不是看 HTTP 码。两者都看。
        if str(payload.get("status")) != "1":
            raise MusicError(
                f"搜索接口拒绝：status={payload.get('status')!r} "
                f"error_code={payload.get('error_code')!r}",
                status=ActionStatus.FAILED,
            )

        rows = ((payload.get("data") or {}).get("lists") or [])[: max(1, limit)]
        tracks: list[Track] = []
        for row in rows:
            title = str(row.get("SongName") or "").strip()
            if not title:
                continue
            duration = row.get("Duration")
            tracks.append(
                Track(
                    title=title,
                    artist=str(row.get("SingerName") or "").strip(),
                    duration_s=int(duration) if isinstance(duration, int | float) else None,
                    hash=str(row.get("FileHash") or "").strip() or None,
                    album_id=str(row.get("AlbumID") or "").strip() or None,
                    provider=self.name,
                )
            )
        return tracks

    # —————————————————————— ③ 播放 ——————————————————————

    def _target_url(self, track: Track | None, query: str | None) -> tuple[str, str]:
        """返回 `(url, mode)`。有 hash 就直链歌曲页，否则退回搜索结果页。"""
        if track is not None and track.hash:
            url = SONG_PAGE.format(hash=track.hash)
            if track.album_id:
                url = f"{url}&album_id={track.album_id}"
            return url, "song-page"
        text = (query or (track.query() if track is not None else "") or "").strip()
        if not text:
            raise MusicError(
                "这首歌没有可播放的指纹（hash），也没给搜索词，无法定位",
                status=ActionStatus.FAILED,
            )
        return SEARCH_PAGE.format(query=quote(text)), "search-page"

    async def play(
        self,
        track: Track | None,
        *,
        query: str | None = None,
        cancel: CancelToken | None = None,
    ) -> PlayTarget:
        if cancel is not None:
            cancel.raise_if_cancelled()
        url, mode = self._target_url(track, query)
        opened, detail = await asyncio.to_thread(self._opener, url)
        return PlayTarget(
            url=url,
            opened=opened,
            mode=mode,
            detail=detail
            or ("已打开浏览器，页面里的播放按钮需要点一下" if mode == "search-page" else ""),
        )
