"""音乐世界的契约：跑马灯还原、搜索解析、播放兜底的诚实边界。

这个文件里最值钱的一个测试是 `test_rolling_samples_converge_to_one_song`：
三个**字面**的滚动样本（2026-12 从真实酷狗主窗口抓的）必须还原成同一句。
它是 `unmarquee()` 唯一的意义所在——那段"锚点右侧 + 锚点左侧"看起来像随手拼的
字符串，如果没有这条测试锁着，下一个人会觉得它写错了然后"修"成 `split(' - ')`。
"""

from __future__ import annotations

import asyncio
from urllib.parse import quote

import httpx
import pytest

from universal_agent.extensions.capabilities.contracts.types import ActionStatus, ToolContext
from universal_agent.extensions.worlds.music.model import Track
from universal_agent.extensions.worlds.music.providers.fake import FakeMusicProvider
from universal_agent.extensions.worlds.music.providers.kugou import (
    KuGouProvider,
    parse_track,
    unmarquee,
)
from universal_agent.extensions.worlds.music.seam import (
    NOW_PLAYING,
    PLAY,
    SEARCH,
    MusicError,
    MusicSeam,
)
from universal_agent.extensions.worlds.music.tools import PlayArgs, SearchArgs, build_music_tools

# 实测样本 A：同一首歌（郑浩、冰洁《琵琶曲》）在 6 秒内的连续相位。
# 标题是**逐字旋转**的环，[2][3][4] 里 ` - 酷狗音乐` 被切在边界上——
# 这是约 1/4 的常态，不是偶发。第一版用 `find(anchor)` 直接在这里失败，
# 真实机器上把"当前歌曲"读成了「桌面歌词」。
ROLLING_SAMPLES = (
    " - 酷狗音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版)",
    "- 酷狗音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版) ",
    " 酷狗音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版) -",
    "酷狗音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版) - ",
    "音乐 郑浩、冰洁 - 琵琶曲 (DJ筱轩版) - 酷狗",
)
EXPECTED = "郑浩、冰洁 - 琵琶曲 (DJ筱轩版)"

# 实测样本 B：另一首歌的三个相位，用来确认还原规则不是对某一个标题凑出来的。
ROLLING_SAMPLES_B = (
    "语动感版) - 酷狗音乐 DJ阿智、DJ阿布 - 先说谎的人 (苍白的话",
    "感版) - 酷狗音乐 DJ阿智、DJ阿布 - 先说谎的人 (苍白的话语动",
    ") - 酷狗音乐 DJ阿智、DJ阿布 - 先说谎的人 (苍白的话语动感版",
)
EXPECTED_B = "DJ阿智、DJ阿布 - 先说谎的人 (苍白的话语动感版)"

# 辅助窗口：常驻、标题固定、同样带锚点。切歌瞬间主窗口标题为空时它就成了唯一候选。
DESKTOP_LYRIC_WINDOW = "桌面歌词 - 酷狗音乐"

# 真实接口的响应形状（截取了字段，未编造字段名）。
SEARCH_PAYLOAD = {
    "status": 1,
    "error_code": 0,
    "data": {
        "total": 3,
        "lists": [
            {
                "SongName": "虞美人",
                "SingerName": "云菲菲",
                "FileHash": "7E8956ADED42C6A535F92EC526D1834B",
                "AlbumID": "586601",
                "Duration": 223,
            },
            {
                "SongName": "虞美人 (DJ氛围版)",
                "SingerName": "DJ驰仔",
                "FileHash": "EA6860A3036D24E6553E27556024AFC6",
                "AlbumID": "167423304",
                "Duration": 215,
            },
        ],
    },
}


def _ctx() -> ToolContext:
    return ToolContext(session_id="music-test", turn=1, step=1)


def _provider(
    *,
    titles: list[str] | None = None,
    payload: dict[str, object] | None = None,
    status_code: int = 200,
    opened: tuple[bool, str] = (True, ""),
    resample_delay_s: float = 0.0,
) -> tuple[KuGouProvider, list[str]]:
    """造一个不出网、不碰窗口、不弹浏览器的 provider。"""
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keyword = request.url.params["keyword"]
        assert keyword
        body = SEARCH_PAYLOAD if payload is None else payload
        # 空结果要能测出来：真实的酷狗对不存在的关键词返回 `lists: []`，
        # 而不是报错。mock 必须复现这一点，否则"搜索无结果"这条分支永远测不到。
        if payload is None and "不存在" in keyword:
            body = {"status": 1, "error_code": 0, "data": {"total": 0, "lists": []}}
        return httpx.Response(status_code, json=body)

    provider = KuGouProvider(
        user_agent="test-agent",
        transport=httpx.MockTransport(handler),
        title_reader=lambda: titles if titles is not None else [],
        opener=lambda url: (seen_urls.append(url), opened)[1],
        resample_delay_s=resample_delay_s,
    )
    return provider, seen_urls


# —————————————————————— ① 跑马灯还原 ——————————————————————


def test_every_rotation_phase_converges_to_one_song() -> None:
    """六秒内的每个相位都必须还原成同一句——包括锚点被切在边界上的那几个。"""
    for sample in ROLLING_SAMPLES:
        merged, complete = unmarquee(sample)
        assert merged == EXPECTED, sample
        assert complete is True


def test_second_song_converges_too() -> None:
    """换一首歌再验一遍：还原规则不能只对某个标题凑巧成立。"""
    for sample in ROLLING_SAMPLES_B:
        merged, complete = unmarquee(sample)
        assert merged == EXPECTED_B, sample
        assert complete is True


def test_unmarquee_without_anchor_is_not_confident() -> None:
    merged, complete = unmarquee("某个不认识的窗口标题")
    assert merged == "某个不认识的窗口标题"
    assert complete is False


def test_desktop_lyric_window_is_not_a_track() -> None:
    """「桌面歌词」是常驻辅助窗口，标题固定带锚点——不能当成正在播放的歌。"""
    merged, _ = unmarquee(DESKTOP_LYRIC_WINDOW)
    assert merged == "桌面歌词"

    async def run() -> None:
        # 主窗口标题空掉的那一瞬间，只剩辅助窗口可读。此时宁可报 UNREACHABLE，
        # 也不能返回一首叫「桌面歌词」的歌。
        provider, _ = _provider(titles=[DESKTOP_LYRIC_WINDOW])
        with pytest.raises(MusicError) as info:
            await provider.now_playing()
        assert info.value.status is ActionStatus.UNREACHABLE

    asyncio.run(run())


def test_main_window_wins_over_desktop_lyric_window() -> None:
    async def run() -> None:
        provider, _ = _provider(titles=[DESKTOP_LYRIC_WINDOW, ROLLING_SAMPLES[2]])
        state = await provider.now_playing()
        assert state.track is not None
        assert state.track.artist == "郑浩、冰洁"
        assert state.confident is True

    asyncio.run(run())


def test_parse_track_splits_on_first_separator_only() -> None:
    track = parse_track("某人 - 歌名 - 副标题", provider="kugou")
    assert track is not None
    assert track.artist == "某人"
    assert track.title == "歌名 - 副标题"


def test_parse_track_without_artist_keeps_whole_title() -> None:
    track = parse_track("着一个人 (说唱版)", provider="kugou")
    assert track is not None
    assert track.artist == ""
    assert track.title == "着一个人 (说唱版)"


def test_now_playing_reads_injected_window_title() -> None:
    async def run() -> None:
        provider, _ = _provider(titles=[ROLLING_SAMPLES[0]])
        state = await provider.now_playing()
        assert state.track is not None
        assert state.track.artist == "郑浩、冰洁"
        assert state.track.title == "琵琶曲 (DJ筱轩版)"
        assert state.confident is True
        assert state.source == "window-title"
        assert state.raw == ROLLING_SAMPLES[0]

    asyncio.run(run())


def test_now_playing_without_player_window_is_unreachable() -> None:
    async def run() -> None:
        provider, _ = _provider(titles=["记事本", "计算器"])
        with pytest.raises(MusicError) as info:
            await provider.now_playing()
        assert info.value.status is ActionStatus.UNREACHABLE
        # 提示里必须给出"别编歌"这条，模型最容易在这里补一个幻觉歌名。
        assert "不要凭空编" in info.value.message

    asyncio.run(run())


def test_now_playing_resamples_once_when_brackets_unbalanced() -> None:
    """首读不可用（缺字/括号不配平）时重读一次，第二次可用就采用第二次。"""

    async def run() -> None:
        reads = [
            "某人 - 歌名 (未闭合 - 酷狗音乐",  # 括号不配平
            ROLLING_SAMPLES_B[2],
        ]
        provider = KuGouProvider(
            user_agent="test-agent",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
            title_reader=lambda: [reads.pop(0)] if reads else [ROLLING_SAMPLES_B[2]],
            opener=lambda _url: (True, ""),
            resample_delay_s=0.0,
        )
        state = await provider.now_playing()
        assert state.track is not None
        assert state.track.title == "先说谎的人 (苍白的话语动感版)"
        assert state.confident is True
        assert reads == []  # 确实只重读了一次

    asyncio.run(run())


def test_now_playing_resamples_when_main_window_title_is_blank() -> None:
    """切歌瞬间主窗口标题为空，只剩辅助窗口：重读一次就能拿到真歌名。"""

    async def run() -> None:
        reads = [[DESKTOP_LYRIC_WINDOW], [DESKTOP_LYRIC_WINDOW, ROLLING_SAMPLES[4]]]
        provider = KuGouProvider(
            user_agent="test-agent",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
            title_reader=lambda: reads.pop(0) if reads else [ROLLING_SAMPLES[4]],
            opener=lambda _url: (True, ""),
            resample_delay_s=0.0,
        )
        state = await provider.now_playing()
        assert state.track is not None
        assert state.track.artist == "郑浩、冰洁"

    asyncio.run(run())


def test_now_playing_marks_truncated_title_not_confident() -> None:
    """只剩歌名（切不出歌手）时不能标成"可信"——那是被截断的标题。"""

    async def run() -> None:
        provider, _ = _provider(titles=["着一个人 (说唱版) - 酷狗音乐"])
        state = await provider.now_playing()
        assert state.track is not None
        assert state.confident is False

    asyncio.run(run())


# —————————————————————— ② 搜歌 ——————————————————————


def test_search_parses_real_payload_shape() -> None:
    async def run() -> None:
        provider, _ = _provider()
        tracks = await provider.search("虞美人", limit=2)
        assert [t.title for t in tracks] == ["虞美人", "虞美人 (DJ氛围版)"]
        assert tracks[0].artist == "云菲菲"
        assert tracks[0].hash == "7E8956ADED42C6A535F92EC526D1834B"
        assert tracks[0].duration_s == 223
        assert tracks[0].provider == "kugou"
        # 歌名里的书名号/后缀原样保留：清洗它等于替用户猜。
        assert tracks[1].album_id == "167423304"

    asyncio.run(run())


def test_search_api_rejection_is_error_not_empty_list() -> None:
    """`status != 1` 必须报错。返回空列表会被模型读成"这首歌不存在"。"""

    async def run() -> None:
        provider, _ = _provider(payload={"status": 0, "error_code": 20010, "data": {}})
        with pytest.raises(MusicError) as info:
            await provider.search("随便", limit=2)
        assert "20010" in info.value.message
        assert info.value.status is ActionStatus.FAILED

    asyncio.run(run())


def test_search_blank_query_raises() -> None:
    async def run() -> None:
        provider, _ = _provider()
        with pytest.raises(MusicError):
            await provider.search("   ", limit=3)

    asyncio.run(run())


# —————————————————————— ③ 播放兜底 ——————————————————————


def test_play_links_song_page_when_hash_known() -> None:
    async def run() -> None:
        provider, seen = _provider()
        track = Track(
            title="虞美人",
            artist="云菲菲",
            hash="ABC123",
            album_id="586601",
            provider="kugou",
        )
        target = await provider.play(track)
        assert target.mode == "song-page"
        assert target.opened is True
        assert "hash=ABC123" in target.url
        assert "album_id=586601" in target.url
        assert seen == [target.url]

    asyncio.run(run())


def test_play_falls_back_to_search_page_without_hash() -> None:
    async def run() -> None:
        provider, seen = _provider()
        target = await provider.play(None, query="虞美人 云菲菲")
        assert target.mode == "search-page"
        assert quote("虞美人 云菲菲") in target.url
        # 兜底路线必须自报"还要用户点一下"，否则模型会对用户说"已经播了"。
        assert "点一下" in target.detail
        assert seen == [target.url]

    asyncio.run(run())


def test_play_without_hash_uses_track_label_as_query() -> None:
    async def run() -> None:
        provider, _ = _provider()
        track = Track(title="孤勇者", artist="陈奕迅", provider="kugou")
        target = await provider.play(track)
        assert target.mode == "search-page"
        assert quote("陈奕迅 - 孤勇者") in target.url

    asyncio.run(run())


def test_seam_rejects_play_with_neither_track_nor_query() -> None:
    async def run() -> None:
        seam = MusicSeam()
        seam.register(FakeMusicProvider())
        with pytest.raises(MusicError):
            await seam.play(None)

    asyncio.run(run())


def test_clamp_limit_caps_provider_request() -> None:
    async def run() -> None:
        seam = MusicSeam(default_limit=3, hard_max_limit=5)
        provider, _ = _provider()
        seam.register(provider)
        tracks = await seam.search("虞美人", limit=99)
        assert len(tracks) <= 5

    asyncio.run(run())


# —————————————————————— 工具层 ——————————————————————


def test_no_provider_registers_no_tools() -> None:
    assert build_music_tools(MusicSeam()) == []


def test_provider_registers_all_three_tools() -> None:
    seam = MusicSeam()
    seam.register(FakeMusicProvider())
    tools = build_music_tools(seam)
    assert [t.name for t in tools] == ["music_now_playing", "music_search", "music_play"]
    assert {t.world for t in tools} == {"music"}


def test_capability_subset_registers_only_that_tool() -> None:
    class SearchOnly:
        name = "search-only"
        capabilities = frozenset({SEARCH})

        async def now_playing(self, *, cancel=None):  # pragma: no cover
            raise NotImplementedError

        async def search(self, query, *, limit, cancel=None):  # pragma: no cover
            return []

        async def play(self, track, *, query=None, cancel=None):  # pragma: no cover
            raise NotImplementedError

    seam = MusicSeam()
    seam.register(SearchOnly())
    assert [t.name for t in build_music_tools(seam)] == ["music_search"]


def test_now_playing_tool_reports_unreachable_as_error() -> None:
    async def run() -> None:
        provider, _ = _provider(titles=[])
        seam = MusicSeam()
        seam.register(provider)
        tool = {t.name: t for t in build_music_tools(seam)}["music_now_playing"]
        result = await tool.handler(_ctx(), tool.args_model())
        assert result.is_error is True
        assert result.action is not None
        assert result.action.status is ActionStatus.UNREACHABLE

    asyncio.run(run())


def test_search_tool_surfaces_hash_and_empty_is_mismatch() -> None:
    async def run() -> None:
        provider, _ = _provider()
        seam = MusicSeam()
        seam.register(provider)
        tool = {t.name: t for t in build_music_tools(seam)}["music_search"]

        hit = await tool.handler(_ctx(), SearchArgs(query="虞美人", limit=2))
        assert hit.is_error is False
        assert "hash=7E8956ADED42C6A535F92EC526D1834B" in hit.content
        assert hit.value["count"] == 2  # type: ignore[index]

        miss = await tool.handler(_ctx(), SearchArgs(query="不存在的歌名", limit=2))
        assert miss.action is not None
        assert miss.action.status is ActionStatus.MISMATCH

    asyncio.run(run())


def test_play_tool_does_not_claim_success_when_browser_failed() -> None:
    """浏览器没起来时必须报错。`opened=False` 被当成成功是最伤信任的一种。"""

    async def run() -> None:
        provider, _ = _provider(opened=(False, "系统没有可用的浏览器"))
        seam = MusicSeam()
        seam.register(provider)
        tool = {t.name: t for t in build_music_tools(seam)}["music_play"]
        result = await tool.handler(_ctx(), PlayArgs(query="虞美人"))
        assert result.is_error is True
        assert result.action is not None
        assert result.action.status is ActionStatus.FAILED
        assert "不要声称已经开始播放" in result.content

    asyncio.run(run())


def test_play_tool_warns_last_click_belongs_to_user() -> None:
    async def run() -> None:
        provider, _ = _provider()
        seam = MusicSeam()
        seam.register(provider)
        tool = {t.name: t for t in build_music_tools(seam)}["music_play"]
        result = await tool.handler(_ctx(), PlayArgs(query="虞美人"))
        assert result.is_error is False
        assert "最后一下需要他点" in result.content
        # 工具描述本身就带着这条规矩：模型每次读 schema 都会看到。
        assert "不会自己点播放键" in tool.description

    asyncio.run(run())


def test_play_tool_uses_hash_when_given() -> None:
    async def run() -> None:
        provider, _ = _provider()
        seam = MusicSeam()
        seam.register(provider)
        tool = {t.name: t for t in build_music_tools(seam)}["music_play"]
        result = await tool.handler(
            _ctx(), PlayArgs(hash="ABC123", title="虞美人", artist="云菲菲")
        )
        assert result.value["mode"] == "song-page"  # type: ignore[index]
        assert "ABC123" in result.content

    asyncio.run(run())


def test_fake_provider_is_offline_and_never_claims_opened() -> None:
    async def run() -> None:
        provider = FakeMusicProvider()
        state = await provider.now_playing()
        assert state.source == "fake"
        target = await provider.play(state.track)
        assert target.opened is False
        assert "假播放器" in target.detail
        assert provider.opened_urls == [target.url]

    asyncio.run(run())


def test_fake_provider_search_filters_instead_of_returning_everything() -> None:
    async def run() -> None:
        provider = FakeMusicProvider()
        assert await provider.search("虞美人", limit=5)
        assert await provider.search("完全不相干的词", limit=5) == []

    asyncio.run(run())


def test_seam_capabilities_cover_provider_protocol() -> None:
    """Protocol 是运行时检查的：provider 少一个方法就该在注册时看得出来。"""

    async def run() -> None:
        seam = MusicSeam()
        provider = FakeMusicProvider()
        seam.register(provider)
        assert seam.has(NOW_PLAYING) and seam.has(SEARCH) and seam.has(PLAY)
        assert seam.names() == ("fake",)

    asyncio.run(run())
