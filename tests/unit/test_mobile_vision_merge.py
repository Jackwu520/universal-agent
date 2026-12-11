"""范式 B 的 observe 汇流测试：控件树客观不可用时自动看图，结果并进同一套编号。

守的是四件事：

1. **触发条件客观可算**：只有空树、或全是没文字的图标才看图；熄屏/锁屏绝不看图
   （那时树为空说明的是屏幕，不是界面内容，C1）；
2. **树可用时一次视觉调用都不发生**——视觉慢、贵、会编（P3）；
3. **编号统一**：视觉候选接在树节点编号之后，`tap(node=n)` 不必知道来自哪条通道；
4. **失败不影响主链路**：视觉报错或输出解析不出时，observe 仍成功，树照常返回。

全部离线，不证明真机命中率。
"""

from __future__ import annotations

from universal_agent.extensions.capabilities.contracts.types import ActionStatus, ToolContext
from universal_agent.extensions.worlds.mobile.providers.fake import FakeMobileStore
from universal_agent.extensions.worlds.mobile.resources.model import MobileError, UiNode
from universal_agent.extensions.worlds.mobile.resources.vision import (
    parse_enumeration,
)
from universal_agent.extensions.worlds.mobile.services.caps import (
    ObserveArgs,
    TapArgs,
    build_mobile_tools,
    visual_trigger,
)

_CTX = ToolContext(session_id="s_merge", turn=0, step=0)

_ENUM_REPLY = (
    '```json\n{"summary": "浏览器首页，顶部是搜索框", "items": ['
    '{"label": "搜索框", "x": 500, "y": 120},'
    '{"label": "刷新", "x": 920, "y": 120}'
    "]}\n```"
)


class FakeEnumerator:
    """只实现 enumerate 的最小假视觉；model 名用于归因记录。"""

    model = "fake-vision"

    def __init__(self, reply: str = _ENUM_REPLY, *, fail: bool = False) -> None:
        self.reply = reply
        self.fail = fail
        self.calls = 0

    async def enumerate(self, *, image_png: bytes, image_size: tuple[int, int]) -> str:
        self.calls += 1
        if self.fail:
            raise MobileError(ActionStatus.FAILED, "视觉端点不可用")
        return self.reply


class CapturingStore(FakeMobileStore):
    """记录 capture_png 调用次数，用来证明"树可用时没看图"。"""

    def __init__(self) -> None:
        super().__init__()
        self.capture_calls = 0

    async def capture_png(self) -> bytes:
        self.capture_calls += 1
        return await super().capture_png()


class VaryingStore(CapturingStore):
    """每帧截图字节都不同（滚动、动画、时钟）。

    用来证明"缓存不看像素"：日志里时钟每分钟改一次像素，若按图哈希做键，
    一次 26 秒的枚举会假性失效；代次键不受渲染噪声影响。
    """

    def __init__(self) -> None:
        super().__init__()
        self.frame = 0

    async def capture_png(self) -> bytes:
        self.frame += 1
        # IEND 之后追加字节：不影响 IHDR（png_size 仍能读），只改变整体字节。
        return await super().capture_png() + b"\x00" * self.frame


def _tools(store: FakeMobileStore, vision: object, **kwargs: object):
    return {t.name: t for t in build_mobile_tools(store, vision=vision, **kwargs)}  # type: ignore[arg-type]


# —————————————————————————— 触发条件是纯函数 ——————————————————————————


def test_trigger_on_empty_tree_when_awake() -> None:
    store = FakeMobileStore()
    store.set_screen(foreground=store.foreground, nodes=[])
    snap = __import__("asyncio").run(store.observe())
    assert visual_trigger(snap) == "tree_empty"


def test_trigger_on_nodes_without_any_label() -> None:
    store = FakeMobileStore()
    store.set_screen(
        foreground=store.foreground,
        nodes=[UiNode(index=0, clickable=True, bounds=(0, 0, 10, 10))],
    )
    snap = __import__("asyncio").run(store.observe())
    assert visual_trigger(snap) == "no_labels"


def test_no_trigger_when_tree_has_labels() -> None:
    store = FakeMobileStore()
    snap = __import__("asyncio").run(store.observe())
    assert visual_trigger(snap) is None


def test_no_trigger_when_screen_unseen() -> None:
    """熄屏时树为空是屏幕造成的，看图也看不到应用界面（C1）。"""
    store = FakeMobileStore()
    store.set_screen(foreground=store.foreground, nodes=[])
    store.screen = "off"
    snap = __import__("asyncio").run(store.observe())
    assert snap.unseen is not None
    assert visual_trigger(snap) is None


# —————————————————————————— observe 汇流 ——————————————————————————


async def test_empty_tree_gets_vision_candidates_with_continuous_index() -> None:
    store = CapturingStore()
    store.set_screen(foreground=store.foreground, nodes=[])
    vision = FakeEnumerator()
    tools = _tools(store, vision, auto_vision=True)

    outcome = await tools["mobile_observe"].handler(_CTX, ObserveArgs())

    assert outcome.is_error is False
    assert vision.calls == 1
    assert store.capture_calls == 1
    assert "已自动看图补充 2 个节点" in outcome.content
    assert "[0] Node 「搜索框」" in outcome.content
    assert "[1] Node 「刷新」" in outcome.content
    assert "来源 vision" in outcome.content


async def test_tree_available_never_calls_vision() -> None:
    """树里有带文字的节点时，一次视觉都不该发生。"""
    store = CapturingStore()
    vision = FakeEnumerator()
    tools = _tools(store, vision, auto_vision=True)

    outcome = await tools["mobile_observe"].handler(_CTX, ObserveArgs())

    assert outcome.is_error is False
    assert vision.calls == 0
    assert store.capture_calls == 0
    assert "已自动看图" not in outcome.content


async def test_vision_candidates_can_be_tapped_by_node() -> None:
    """编号统一：视觉节点的 [n] 能直接给 tap 用。

    但**判定只到"猜的位置"为止**：这里曾经靠一个误判才通过——视觉候选被算进界面
    指纹，而动作后的快照没有候选，于是"界面变了"永远成立，点击被报成
    "命中可点控件，界面发生变化"。真实情况是：落点未经控件树核对，
    它到底有没有被点上、点在按钮里还是外面，谁都不知道。
    """
    store = CapturingStore()
    store.set_screen(foreground=store.foreground, nodes=[])
    vision = FakeEnumerator()
    tools = _tools(store, vision, auto_vision=True)

    observed = await tools["mobile_observe"].handler(_CTX, ObserveArgs())
    assert "[0] Node 「搜索框」" in observed.content

    # 视觉节点 bounds 是 (x,y,x,y) 的点，tap 取中心仍是该点。
    tapped = await tools["mobile_tap"].handler(_CTX, TapArgs(node=0))
    assert "已点击 节点 [0]" in tapped.content
    assert "搜索框" in tapped.content
    assert "视觉落点" in tapped.content, "猜出来的落点必须自报家门，不能说成命中了控件"


async def test_vision_failure_does_not_break_observe() -> None:
    """视觉是兜底不是主链路：它挂了，observe 仍要成功返回树。"""
    store = CapturingStore()
    store.set_screen(foreground=store.foreground, nodes=[])
    vision = FakeEnumerator(fail=True)
    tools = _tools(store, vision, auto_vision=True)

    outcome = await tools["mobile_observe"].handler(_CTX, ObserveArgs())

    assert outcome.is_error is False
    assert vision.calls == 1
    assert "已自动看图" not in outcome.content


async def test_auto_vision_off_by_default() -> None:
    """默认关：没显式打开就绝不自动看图。"""
    store = CapturingStore()
    store.set_screen(foreground=store.foreground, nodes=[])
    vision = FakeEnumerator()
    tools = _tools(store, vision)

    outcome = await tools["mobile_observe"].handler(_CTX, ObserveArgs())

    assert outcome.is_error is False
    assert vision.calls == 0
    assert store.capture_calls == 0


async def test_same_screen_reuses_cache_within_ttl() -> None:
    """同一代内连续 observe 不该重复看图（一次枚举 13~26 秒）。"""
    store = CapturingStore()
    store.set_screen(foreground=store.foreground, nodes=[])
    vision = FakeEnumerator()
    tools = _tools(store, vision, auto_vision=True)

    await tools["mobile_observe"].handler(_CTX, ObserveArgs())
    second = await tools["mobile_observe"].handler(_CTX, ObserveArgs())

    assert vision.calls == 1
    assert store.capture_calls == 1
    assert "已自动看图补充 2 个节点" in second.content


async def test_write_action_invalidates_enumeration() -> None:
    """执行过写动作，就必须重新枚举——屏幕可能已经换了内容。

    不能靠截图哈希判断"屏幕变了没有"：状态栏时钟每分钟改一次像素，
    而枚举一次要 13~26 秒，跨整分钟的概率接近一半，哈希会假性失效。
    """
    store = CapturingStore()
    store.set_screen(foreground=store.foreground, nodes=[])
    vision = FakeEnumerator()
    tools = _tools(store, vision, auto_vision=True)

    await tools["mobile_observe"].handler(_CTX, ObserveArgs())
    assert vision.calls == 1

    await tools["mobile_tap"].handler(_CTX, TapArgs(node=0))
    await tools["mobile_observe"].handler(_CTX, ObserveArgs())

    assert vision.calls == 2


async def test_pixel_changes_alone_do_not_invalidate_enumeration() -> None:
    """纯像素变化（时钟跳分、动画）不该让编号失效。"""
    store = VaryingStore()
    store.set_screen(foreground=store.foreground, nodes=[])
    vision = FakeEnumerator()
    tools = _tools(store, vision, auto_vision=True)

    await tools["mobile_observe"].handler(_CTX, ObserveArgs())
    await store.capture_png()  # 模拟时钟跳分：屏幕上确实变了几个像素
    await tools["mobile_observe"].handler(_CTX, ObserveArgs())

    assert store.frame == 2, "两帧字节确实不同"
    assert vision.calls == 1, "但缓存不该因此失效"


async def test_read_only_tools_do_not_invalidate_enumeration() -> None:
    """读工具不该让编号失效：device_info / screenshot 不改变屏幕内容。"""
    store = CapturingStore()
    store.set_screen(foreground=store.foreground, nodes=[])
    vision = FakeEnumerator()
    tools = _tools(store, vision, auto_vision=True)

    await tools["mobile_observe"].handler(_CTX, ObserveArgs())
    await tools["mobile_device_info"].handler(_CTX, object())
    await tools["mobile_observe"].handler(_CTX, ObserveArgs())

    assert vision.calls == 1


async def test_tap_reuses_the_same_enumeration_as_observe() -> None:
    """observe 看到的 [n] 与 tap 实际点的必须是同一个元素。

    真机上枚举一次要 13~18 秒，而 `tap` 出发前会重新观察。若这一跳重新枚举，
    模型拿着 [0] 却点到别的图标——真机实测两次枚举同一屏，坐标已经有 280/291
    的差异。截图哈希保证同屏必得同一份枚举。
    """
    store = CapturingStore()
    store.set_screen(foreground=store.foreground, nodes=[])
    vision = FakeEnumerator()
    tools = _tools(store, vision, auto_vision=True)

    seen = await tools["mobile_observe"].handler(_CTX, ObserveArgs())
    snapshot = seen.value
    node = snapshot["nodes"][0]  # type: ignore[index]

    tapped = await tools["mobile_tap"].handler(_CTX, TapArgs(node=node["index"]))

    assert vision.calls == 1, "tap 不该重新看图"
    assert node["text"] in tapped.content


# —————————————————————————— 解析容错 ——————————————————————————


def test_parse_enumeration_handles_code_fence() -> None:
    parsed = parse_enumeration(_ENUM_REPLY)
    assert parsed is not None
    summary, items = parsed
    assert summary == "浏览器首页，顶部是搜索框"
    assert items == [("搜索框", 500.0, 120.0), ("刷新", 920.0, 120.0)]


def test_parse_enumeration_caps_at_twelve() -> None:
    items = ",".join(f'{{"label": "n{i}", "x": {i}, "y": 1}}' for i in range(20))
    parsed = parse_enumeration('{"summary":"x","items":[' + items + "]}")
    assert parsed is not None
    assert len(parsed[1]) == 12


def test_parse_enumeration_returns_none_on_garbage() -> None:
    assert parse_enumeration("模型说它看不到") is None
    assert parse_enumeration('{"summary":"x"}') is None
    assert parse_enumeration("") is None


def test_parse_enumeration_salvages_items_from_truncated_json() -> None:
    """max_tokens 掐断的回复必须救回已完整的 item，不能整体判失败。

    真机原样：2560x1600 平板桌面，模型列了 20 个元素，回复断在第 21 个
    `{"label": "便签", ` 中间。整体 `json.loads` 必失败——旧实现直接返回 None，
    于是"空树 → 自动看图"这条兜底在真机上静默失效，一个节点都补不出来。
    """
    truncated = (
        '{"summary": "手机主屏幕，显示应用图标和底部Dock栏", "items": ['
        '{"label": "天气", "x": 139, "y": 180}, '
        '{"label": "日历", "x": 283, "y": 180}, '
        '{"label": "相机", "x": 426, "y": 180}, '
        '{"label": "便签", '
    )
    parsed = parse_enumeration(truncated)
    assert parsed is not None
    summary, items = parsed
    assert summary == "手机主屏幕，显示应用图标和底部Dock栏"
    assert items == [("天气", 139.0, 180.0), ("日历", 283.0, 180.0), ("相机", 426.0, 180.0)]


def test_parse_enumeration_truncated_still_honours_limit() -> None:
    """截断兜底不能绕开 12 个上限：捞回来多少都得截到 limit。"""
    head = '{"summary":"x","items":['
    full = ",".join(f'{{"label": "n{i}", "x": {i}, "y": 1}}' for i in range(20))
    parsed = parse_enumeration(head + full + ', {"label": "tail", ')
    assert parsed is not None
    assert len(parsed[1]) == 12


def test_parse_enumeration_truncated_without_summary_keeps_items() -> None:
    """summary 本身也被掐断时，item 仍然可用；summary 留空而不是编一个。"""
    parsed = parse_enumeration('{"items": [{"label": "确定", "x": 500, "y": 900}, {"label": "取')
    assert parsed is not None
    summary, items = parsed
    assert summary == ""
    assert items == [("确定", 500.0, 900.0)]
