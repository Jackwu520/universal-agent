"""模型可见的音乐工具。

三个动作对应一句人话的三个断点：「现在放的是什么」「帮我把相似的找出来」
「去放」。工具描述里把那句人话写进去，因为模型最容易犯的错不是不会调工具，
而是**跳步**——没读当前曲目就开始推荐，最后推的是它自己想象的一首歌。

`music_play` 的描述刻意说清"这一版只把页面打开，最后一下要用户点"。
不这么写，模型会在回执 `opened=True` 之后对用户说"已经帮你播放了"，
而用户那边的酷狗还停在上一首——这类"过度声称完成"是最伤信任的失败。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.extensions.capabilities.contracts.types import (
    ActionResult,
    ActionStatus,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.worlds.music.model import NowPlaying, PlayTarget, Track
from universal_agent.extensions.worlds.music.seam import (
    NOW_PLAYING,
    PLAY,
    SEARCH,
    MusicError,
    MusicSeam,
)
from universal_agent.security.policy.permission import DangerLevel


class _NoArgs(BaseModel):
    """`now_playing` 不需要参数：它问的是"这台机器"，不是"哪个平台"。"""


class SearchArgs(BaseModel):
    query: str = Field(min_length=1, description="搜索词，一般是「歌手 歌名」")
    limit: int = Field(default=5, ge=1, le=20, description="最多返回几条候选")


class PlayArgs(BaseModel):
    query: str = Field(
        default="",
        description="搜索词（一般是「歌手 歌名」）。只在还没搜到歌、要直接用关键词定位时给",
    )
    hash: str = Field(
        default="",
        description="`music_search` 返回的指纹。有它就直链到歌曲页，命中率比关键词高",
    )
    title: str = Field(default="", description="歌名，随指纹一起传，用于回执里说明点了哪首")
    artist: str = Field(default="", description="歌手，随指纹一起传")


def _now_playing_outcome(state: NowPlaying) -> ToolOutcome:
    track = state.track
    if track is None:
        return ToolOutcome(
            content=(
                "读到了播放器窗口，但没解析出歌名。原始标题："
                f"{state.raw or '(空)'}\n"
                "这时不要猜一首歌继续往下做，如实告诉用户读不出来。"
            ),
            is_error=True,
            code=ErrorCode.TOOL_FAILED.value,
            value={"raw": state.raw, "source": state.source},
            action=ActionResult(status=ActionStatus.MISMATCH, detail="标题无法解析"),
        )

    caveat = (
        ""
        if state.confident
        else "\n注意：标题是滚动拼接的，拼接处可能少了一个字，歌名末段不一定完全准确。"
    )
    return ToolOutcome(
        content=(
            f"正在播放：{track.label}\n"
            f"来源：{state.source}"
            f"{f'，时长 {track.duration_s} 秒' if track.duration_s else ''}{caveat}"
        ),
        value={
            "title": track.title,
            "artist": track.artist,
            "duration_s": track.duration_s,
            "confident": state.confident,
            "raw": state.raw,
            "source": state.source,
        },
        action=ActionResult(
            status=ActionStatus.SUCCEEDED if state.confident else ActionStatus.MISMATCH,
            target=track.label,
            observed={"title": track.title, "artist": track.artist},
            detail=None if state.confident else "标题拼接可能丢字",
        ),
    )


def _tracks_outcome(tracks: list[Track], query: str) -> ToolOutcome:
    if not tracks:
        return ToolOutcome(
            content=f"没搜到「{query}」的结果。换个关键词再试，或如实说没找到。",
            value={"query": query, "count": 0},
            action=ActionResult(status=ActionStatus.MISMATCH, detail="搜索无结果"),
        )
    lines = []
    for index, track in enumerate(tracks, start=1):
        minutes, seconds = divmod(track.duration_s or 0, 60)
        extra = (
            f"{track.title}\n   {track.artist or '(未知歌手)'} · {minutes}:{seconds:02d}"
            f" · hash={track.hash}"
            if track.duration_s
            else f"{track.title}\n   {track.artist or '(未知歌手)'} · hash={track.hash}"
        )
        lines.append(f"{index}. {extra}")
    return ToolOutcome(
        content="搜索结果（把 hash 传给 music_play 才能点播）：\n" + "\n".join(lines),
        value={
            "query": query,
            "count": len(tracks),
            "tracks": [track.model_dump() for track in tracks],
        },
        action=ActionResult(
            status=ActionStatus.SUCCEEDED,
            target=query,
            observed={"count": len(tracks)},
        ),
    )


def _play_outcome(target: PlayTarget) -> ToolOutcome:
    if not target.opened:
        return ToolOutcome(
            content=(
                f"播放地址拼好了，但没能替你打开：{target.detail or '未知原因'}\n"
                f"地址：{target.url}\n"
                "请把这个地址给用户，不要声称已经开始播放。"
            ),
            is_error=True,
            code=ErrorCode.TOOL_FAILED.value,
            value={"url": target.url, "mode": target.mode, "opened": False},
            action=ActionResult(
                status=ActionStatus.FAILED, target=target.url, detail=target.detail or None
            ),
        )
    return ToolOutcome(
        content=(
            f"已打开：{target.url}\n"
            f"方式：{target.mode}"
            f"{'（只到搜索结果页，用户需要在页面里点一下播放）' if target.mode == 'search-page' else '（歌曲详情页，点播放键即可）'}\n"
            "**请如实告诉用户页面已经打开、但最后一下需要他点**，不要说你已经帮他播放了。"
        ),
        value={"url": target.url, "mode": target.mode, "opened": True},
        action=ActionResult(
            status=ActionStatus.SUCCEEDED, target=target.url, observed={"mode": target.mode}
        ),
    )


def build_music_tools(seam: MusicSeam) -> list[ToolDefinition]:
    """没有 provider 的能力**不注册**：模型看不到，就不会声称自己能放歌。"""
    tools: list[ToolDefinition] = []

    if seam.has(NOW_PLAYING):

        async def now_playing(_context: ToolContext, _args: _NoArgs) -> ToolOutcome:
            try:
                state = await seam.now_playing(cancel=_context.cancel)
            except MusicError as exc:
                return ToolOutcome(
                    content=f"读不到当前曲目：{exc.message}",
                    is_error=True,
                    code=ErrorCode.TOOL_FAILED.value,
                    action=ActionResult(status=exc.status, detail=exc.message),
                )
            return _now_playing_outcome(state)

        tools.append(
            ToolDefinition(
                name="music_now_playing",
                description=(
                    "读这台电脑上播放器**此刻**在放什么（歌手 + 歌名）。"
                    "用户说「在听这首歌」「跟现在这首相似」时，先调它拿到真实的歌名，"
                    "不要从上下文里猜。读不到会明确报错：这时如实说读不到，"
                    "绝对不要编一首歌继续往下做。"
                ),
                args_model=_NoArgs,
                handler=now_playing,
                danger=DangerLevel.READ,
                concurrency_safe=True,
                source="music",
                world="music",
            )
        )

    if seam.has(SEARCH):

        async def search(context: ToolContext, args: SearchArgs) -> ToolOutcome:
            try:
                tracks = await seam.search(args.query, limit=args.limit, cancel=context.cancel)
            except MusicError as exc:
                return ToolOutcome(
                    content=f"搜索失败：{exc.message}",
                    is_error=True,
                    code=ErrorCode.TOOL_FAILED.value,
                    action=ActionResult(status=exc.status, detail=exc.message),
                )
            return _tracks_outcome(tracks, args.query)

        tools.append(
            ToolDefinition(
                name="music_search",
                description=(
                    "在酷狗曲库里搜歌，返回歌名、歌手、时长和 hash。"
                    "推荐相似歌曲时用它：先自己挑出 3~5 首相似风格的真歌，"
                    "再用它确认真实存在，最后逐首把 hash 交给 music_play。"
                    "**不要凭记忆编歌名**——没搜到的歌点不开。"
                ),
                args_model=SearchArgs,
                handler=search,
                danger=DangerLevel.READ,
                concurrency_safe=True,
                source="music",
                world="music",
            )
        )

    if seam.has(PLAY):

        async def play(context: ToolContext, args: PlayArgs) -> ToolOutcome:
            track = (
                Track(
                    title=args.title or args.hash,
                    artist=args.artist,
                    hash=args.hash or None,
                    provider="music_play",
                )
                if args.hash
                else None
            )
            try:
                target = await seam.play(
                    track, query=args.query or None, cancel=context.cancel
                )
            except MusicError as exc:
                return ToolOutcome(
                    content=f"没法定位要播的歌：{exc.message}",
                    is_error=True,
                    code=ErrorCode.TOOL_FAILED.value,
                    action=ActionResult(status=exc.status, detail=exc.message),
                )
            return _play_outcome(target)

        tools.append(
            ToolDefinition(
                name="music_play",
                description=(
                    "在酷狗里播放指定的歌：有 hash 就打开那首歌的页面，"
                    "只有关键词就打开搜索结果页。会唤起系统默认浏览器。"
                    "**这一版不会自己点播放键**，页面打开后最后一下要用户来点——"
                    "回执里 opened=True 只代表浏览器起来了，不代表歌已经在放，"
                    "对用户必须这么说。"
                ),
                args_model=PlayArgs,
                handler=play,
                # 会拉起外部程序，所以是 EXEC 而不是 WRITE：它改的不是文件。
                danger=DangerLevel.EXEC,
                source="music",
                world="music",
            )
        )

    return tools
