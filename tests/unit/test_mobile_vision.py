"""T3 视觉定位的离线测试：解析、换算、控件树优先、落点校验、归因。

守的是四件在真机上很难看清的事：

1. **坐标空间**：模型给的是千分比，换算必须按屏幕尺寸而不是图片尺寸（缩放过的图也一样）；
2. **控件树优先**：树里有能对上名字的节点时，一次视觉调用都不该发生（贵、慢、会编）；
3. **落点校验**：只认 `hit_test` 会把"编出来的坐标"当成命中，所以标签对不上必须算失败；
4. **失败可归因**：解析不出与没找到是两类不同的失败，下一步完全不同。

这些全部离线。它证明的是"定位逻辑对"，**不证明真机命中率高**——后者由
`.ua/vision_pilot/` 的实测给出（本地 `qwen3.5:9b`：千分比 74/75，弃答 19/21）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from universal_agent.agent.intelligence.contracts.types import (
    BlockEnd,
    BlockStart,
    FinishChunk,
    FinishReason,
    ImageBlock,
    LlmErrorInfo,
    ReasoningDelta,
    TextDelta,
)
from universal_agent.agent.kernel.exceptions.errors import ErrorCode, LlmError
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.worlds.mobile.providers.fake import FakeMobileStore
from universal_agent.extensions.worlds.mobile.resources.attachments import AttachmentStore
from universal_agent.extensions.worlds.mobile.resources.model import (
    LocateResult,
    MobileError,
    UiNode,
)
from universal_agent.extensions.worlds.mobile.resources.vision import (
    OpenAiVisionLocator,
    find_in_tree,
    is_abstention,
    label_at_point,
    label_match,
    labels_agree,
    parse_coordinates,
    to_screen_px,
    visible_label,
    weak_label_match,
)
from universal_agent.extensions.worlds.mobile.services.attribution import FailureKind, classify
from universal_agent.extensions.worlds.mobile.services.caps import LocateArgs, build_mobile_tools
from universal_agent.security.policy.permission import DangerLevel

# —————————————————————————— 输出解析 ——————————————————————————


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"x": 615, "y": 772}', (615.0, 772.0)),
        # 云端模型最常见的坏 JSON：坐标塞进二元数组。
        ('{"x": [503, 186]}', (503.0, 186.0)),
        ('{"x": 497, 302]}', (497.0, 302.0)),
        ("x=120, y=340", (120.0, 340.0)),
        ("[88, 66]", (88.0, 66.0)),
        ("目标在 500 500 附近", (500.0, 500.0)),
        ('<answer>{"x": 1, "y": 2}</answer>', (1.0, 2.0)),
    ],
)
def test_parse_coordinates_reads_every_shape_the_models_actually_emit(
    text: str, expected: tuple[float, float]
) -> None:
    assert parse_coordinates(text) == expected


@pytest.mark.parametrize("text", ["", "图上没有这个控件"])
def test_parse_coordinates_gives_up_when_there_is_no_coordinate(text: str) -> None:
    """解析不出就是解析不出：宁可报"解析失败"，也不从一段话里挑两个数字当坐标。"""
    assert parse_coordinates(text) is None


def test_abstention_is_recognised_from_the_agreed_sentinel() -> None:
    assert is_abstention((-1.0, -1.0)) is True
    assert is_abstention((-1.0, 500.0)) is True
    assert is_abstention((0.0, 0.0)) is False


# —————————————————————————— 千分比换算 ——————————————————————————


def test_thousandths_convert_against_screen_size() -> None:
    assert to_screen_px((500.0, 500.0), (1080, 2340)) == (540, 1170)
    assert to_screen_px((1000.0, 0.0), (1080, 2340)) == (1079, 0)


def test_conversion_clamps_instead_of_returning_off_screen_points() -> None:
    """越界坐标会被 `input tap` 当成手势区或直接拒绝；钳到屏内比把错误抛给模型更省事。"""
    x, y = to_screen_px((1200.0, -30.0), (1080, 2340))
    assert (x, y) == (1079, 0)


# —————————————————————————— 控件树 ——————————————————————————


def _settings_like_nodes() -> list[UiNode]:
    """华为设置页的形状：可点的是匿名容器，文字在不可点的子节点里。"""
    return [
        UiNode(
            index=0,
            class_name="android.widget.LinearLayout",
            clickable=True,
            bounds=(0, 1000, 1080, 1200),
        ),
        UiNode(
            index=1,
            text="蓝牙",
            resource_id="android:id/title",
            class_name="android.widget.TextView",
            bounds=(60, 1040, 400, 1160),
        ),
        UiNode(
            index=2,
            text="WLAN",
            class_name="android.widget.TextView",
            clickable=True,
            bounds=(0, 1300, 1080, 1500),
        ),
    ]


def test_visible_label_reads_text_from_an_anonymous_container() -> None:
    nodes = _settings_like_nodes()
    assert visible_label(nodes[0], nodes) == "蓝牙"
    # 有自己文字的节点不受影响。
    assert visible_label(nodes[2], nodes) == "WLAN"


def test_find_in_tree_prefers_exact_label_then_clickable() -> None:
    nodes = [
        UiNode(index=0, text="蓝牙", bounds=(0, 0, 100, 100)),
        UiNode(index=1, text="蓝牙", clickable=True, bounds=(0, 200, 100, 300)),
    ]
    found = find_in_tree(nodes, "蓝牙")
    assert found is not None
    assert found.index == 1


def test_find_in_tree_matches_description_longer_than_the_label() -> None:
    nodes = _settings_like_nodes()
    assert find_in_tree(nodes, "蓝牙开关") is not None
    assert find_in_tree(nodes, "飞行模式") is None


def test_find_in_tree_will_not_match_a_single_character_label() -> None:
    """反向包含要求标签至少两个字，否则「第1屏，共2屏」里的「1」会命中一切。"""
    nodes = [UiNode(index=0, text="1", bounds=(0, 0, 100, 100))]
    assert find_in_tree(nodes, "第1屏") is None


def test_labels_agree_uses_what_the_user_sees() -> None:
    assert labels_agree("蓝牙", "蓝牙") is True
    assert labels_agree("蓝牙开关", "蓝牙") is True
    assert labels_agree("飞行模式", "设置") is False


def test_label_match_says_which_direction_matched() -> None:
    """证据强度不同：相等 > 标签是目标的一部分 > 目标只是标签里的一段。"""
    assert label_match("蓝牙", "蓝牙") == "exact"
    assert label_match("蓝牙开关", "蓝牙") == "label_in_target"
    assert label_match("蓝牙", "蓝牙已开启") == "target_in_label"
    assert label_match("飞行模式", "设置") is None


def test_weak_label_match_flags_a_hint_sentence_but_not_a_short_label() -> None:
    """真机实测：查「浏览器」命中的是桌面提示「浏览器双指上滑即可展示服务卡片」。"""
    hint = "浏览器双指上滑即可展示服务卡片"
    assert weak_label_match("浏览器", hint) is True
    # 正常情况不能被误伤：「搜索」命中「搜索笔记」是同一个控件。
    assert weak_label_match("搜索", "搜索笔记") is False
    # 相等与反向包含都不算弱。
    assert weak_label_match("蓝牙", "蓝牙") is False
    assert weak_label_match("蓝牙开关", "蓝牙") is False


async def test_tree_hit_on_a_hint_sentence_is_unverified_not_confirmed(tmp_path: Path) -> None:
    """坐标照样给，但结论必须降级：模型要是看到 confirmed，就会以为找到了图标。"""
    vision = _FakeVision(['{"x": 1, "y": 1}'])
    tools, store, _ = _locate_tools(vision, tmp_path)
    store.set_screen(
        foreground=None,
        nodes=[
            UiNode(
                index=0,
                text="浏览器双指上滑即可展示服务卡片",
                clickable=True,
                bounds=(540, 2067, 792, 2239),
            )
        ],
    )

    outcome = await _locate(tools["mobile_locate"], "浏览器")

    assert vision.calls == []
    result = LocateResult.model_validate(outcome.value)
    assert result.source == "tree"
    assert result.confidence == "unverified"
    assert result.landed_label == "浏览器双指上滑即可展示服务卡片"
    # 仍然可用（不是 mismatch），但必须把"这多半是提示语"说给模型听。
    assert outcome.is_error is False
    assert "更长的文字" in outcome.content
    assert "提示" in outcome.content


def test_label_at_point_reads_only_the_smallest_node_covering_the_point() -> None:
    """真机两次实测：模型指对状态栏电池，却从整屏容器上读出了「天气」和「第 1 屏，共 3 屏」。"""
    nodes = [
        UiNode(
            index=0, class_name="ScrollView", text="第 1 屏，共 3 屏", bounds=(0, 0, 1080, 2239)
        ),
        UiNode(index=1, class_name="ViewGroup", clickable=True, bounds=(0, 5, 1080, 1982)),
        UiNode(index=2, text="天气", bounds=(36, 188, 1044, 484)),
    ]
    # 落在状态栏：盖住这个点的最小节点是匿名容器，容器自己的文字不算落点上的文字。
    assert label_at_point(nodes, 945, 44) is None
    # 落在天气卡片上：最小节点就是它自己。
    assert label_at_point(nodes, 500, 300) == "天气"


def test_label_at_point_does_not_borrow_text_from_a_container() -> None:
    nodes = _settings_like_nodes()
    assert label_at_point(nodes, 200, 1100) == "蓝牙"
    # 点在整行里、但不在文字上：这一行是匿名容器，不该拿行里别处的文字来充数。
    assert label_at_point(nodes, 700, 1100) is None


# —————————————————————————— 定位器（模型调用） ——————————————————————————


class _StubAdapter:
    """按脚本吐 chunk 的假 provider；记录它收到过的每个请求。"""

    name = "stub"

    def __init__(self, scripts: list[object]) -> None:
        self._scripts = list(scripts)
        self.requests: list[object] = []
        self.closed = False

    async def stream(self, request, *, cancel=None):
        self.requests.append(request)
        script = self._scripts.pop(0) if self._scripts else []
        if isinstance(script, Exception):
            raise script
        for chunk in script:  # type: ignore[union-attr]
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _text_stream(text: str, finish: FinishReason = FinishReason.STOP) -> list[object]:
    return [
        BlockStart(index=1, kind="text"),
        TextDelta(index=1, text=text),
        BlockEnd(index=1),
        FinishChunk(reason=finish),
    ]


def _reasoning_only_stream(reasoning: str, finish: FinishReason) -> list[object]:
    return [
        BlockStart(index=0, kind="reasoning"),
        ReasoningDelta(index=0, text=reasoning),
        BlockEnd(index=0),
        FinishChunk(reason=finish),
    ]


_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


async def test_locator_returns_raw_text_and_sends_image_plus_description() -> None:
    adapter = _StubAdapter([_text_stream('{"x": 615, "y": 772}')])
    locator = OpenAiVisionLocator(adapter, "qwen3.5:9b")  # type: ignore[arg-type]

    out = await locator.locate(image_png=_PNG, image_size=(1080, 2340), description="设置")

    assert out == '{"x": 615, "y": 772}'
    request = adapter.requests[0]
    assert request.model == "qwen3.5:9b"  # type: ignore[attr-defined]
    assert request.temperature == 0.0  # type: ignore[attr-defined]
    user = request.messages[1]  # type: ignore[attr-defined]
    assert isinstance(user.content[0], ImageBlock)
    assert "目标控件：设置" in user.content[1].text


async def test_locator_retries_only_retryable_errors() -> None:
    retryable = LlmError("429", code=ErrorCode.LLM_RATE_LIMITED, retryable=True)
    fatal = LlmError("bad request", code=ErrorCode.LLM_AUTH, retryable=False)
    adapter = _StubAdapter([retryable, fatal])
    locator = OpenAiVisionLocator(
        adapter,  # type: ignore[arg-type]
        "m",
        attempts=3,
        backoff_s=(0.0,),
    )

    with pytest.raises(MobileError) as excinfo:
        await locator.locate(image_png=_PNG, image_size=(10, 10), description="x")

    # 429 退避重试了一次；不可重试的错误立刻放弃，不白等。
    assert len(adapter.requests) == 2
    assert "bad request" in str(excinfo.value)


async def test_locator_gives_up_after_attempts_are_exhausted() -> None:
    retryable = LlmError("502", code=ErrorCode.LLM_HTTP_ERROR, retryable=True)
    adapter = _StubAdapter([retryable, retryable])
    locator = OpenAiVisionLocator(
        adapter,  # type: ignore[arg-type]
        "m",
        attempts=2,
        backoff_s=(0.0,),
    )

    with pytest.raises(MobileError):
        await locator.locate(image_png=_PNG, image_size=(10, 10), description="x")
    assert len(adapter.requests) == 2


async def test_enumerate_gets_a_bigger_budget_than_locate() -> None:
    """枚举的输出量是定位的十几倍，两者共用一个 max_tokens 会把 JSON 掐断。

    真机证据：2560x1600 桌面一屏 20 个元素，512 token 时回复断在
    `{"label": "便签", ` 中间，`json.loads` 整体失败，兜底静默失效。
    """
    adapter = _StubAdapter(
        [_text_stream('{"x": 1, "y": 2}'), _text_stream('{"summary": "", "items": []}')]
    )
    locator = OpenAiVisionLocator(adapter, "m", max_tokens=512)  # type: ignore[arg-type]

    await locator.locate(image_png=_PNG, image_size=(10, 10), description="x")
    await locator.enumerate(image_png=_PNG, image_size=(10, 10))

    locate_budget = adapter.requests[0].max_tokens  # type: ignore[attr-defined]
    enumerate_budget = adapter.requests[1].max_tokens  # type: ignore[attr-defined]
    assert locate_budget == 512
    assert enumerate_budget > locate_budget


async def test_enumerate_budget_never_drops_below_the_given_max_tokens() -> None:
    """调用方显式调大 max_tokens 时，枚举不能反而比它小。"""
    adapter = _StubAdapter([_text_stream('{"summary": "", "items": []}')])
    locator = OpenAiVisionLocator(adapter, "m", max_tokens=4096)  # type: ignore[arg-type]

    await locator.enumerate(image_png=_PNG, image_size=(10, 10))

    assert adapter.requests[0].max_tokens == 4096  # type: ignore[attr-defined]


async def test_locator_refuses_when_the_model_only_thought_and_ran_out_of_budget() -> None:
    """本地 qwen3.5:9b 不关思考时就是这个形状：正文空、思维链被 max_tokens 截断。

    这时去解析思维链里的数字等于把自言自语当坐标——宁可报错，也不能给一个看似合理的落点。
    """
    adapter = _StubAdapter(
        [_reasoning_only_stream("先看看设置在哪里…大概是 615 772", FinishReason.MAX_TOKENS)]
    )
    locator = OpenAiVisionLocator(adapter, "qwen3.5:9b", max_tokens=512)  # type: ignore[arg-type]

    with pytest.raises(MobileError) as excinfo:
        await locator.locate(image_png=_PNG, image_size=(1080, 2340), description="设置")

    assert "REASONING_EFFORT" in str(excinfo.value)


async def test_locator_reports_an_error_stream_instead_of_empty_text() -> None:
    adapter = _StubAdapter(
        [
            [
                FinishChunk(
                    reason=FinishReason.ERROR,
                    error=LlmErrorInfo(code="llm_bad_response", message="stream broke"),
                )
            ]
        ]
    )
    locator = OpenAiVisionLocator(adapter, "m")  # type: ignore[arg-type]

    with pytest.raises(MobileError) as excinfo:
        await locator.locate(image_png=_PNG, image_size=(10, 10), description="x")

    assert "stream broke" in str(excinfo.value)


async def test_locator_closes_the_adapter_it_owns() -> None:
    adapter = _StubAdapter([])
    locator = OpenAiVisionLocator(adapter, "m")  # type: ignore[arg-type]
    await locator.aclose()
    assert adapter.closed is True


# —————————————————————————— mobile_locate ——————————————————————————


class _FakeVision:
    """按脚本回话的假定位器；记录每次调用的图与描述。"""

    model = "fake-vision"

    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self.calls: list[dict] = []

    async def locate(
        self, *, image_png: bytes, image_size: tuple[int, int], description: str
    ) -> str:
        self.calls.append({"bytes": len(image_png), "size": image_size, "description": description})
        return self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]


def _locate_tools(
    vision: _FakeVision | None, tmp_path: Path
) -> tuple[dict[str, ToolDefinition], FakeMobileStore, AttachmentStore]:
    attachments = AttachmentStore(tmp_path / "attachments", workspace_root=tmp_path)
    store = FakeMobileStore(attachments=attachments)
    tools = build_mobile_tools(store, simulated=True, vision=vision, attachments=attachments)
    return {tool.name: tool for tool in tools}, store, attachments


async def _locate(tool: ToolDefinition, description: str) -> ToolOutcome:
    return await tool.handler(
        ToolContext(session_id="s_test", turn=0, step=0), LocateArgs(description=description)
    )


def test_locate_tool_is_not_registered_without_a_vision_locator() -> None:
    """不配视觉就不该有这个工具：模型看不到它，就不会声称自己"能看图找按钮"。"""
    store = FakeMobileStore()
    names = {tool.name for tool in build_mobile_tools(store, simulated=True)}
    assert "mobile_locate" not in names


def test_locate_tool_is_read_only(tmp_path: Path) -> None:
    """定位器只定位、不点击：执行权留在 mobile_tap，敏感判定也在那边。"""
    tools, _, _ = _locate_tools(_FakeVision(['{"x": 1, "y": 1}']), tmp_path)
    assert tools["mobile_locate"].danger is DangerLevel.READ


async def test_tree_hit_never_calls_the_vision_model(tmp_path: Path) -> None:
    vision = _FakeVision(['{"x": 500, "y": 500}'])
    tools, store, _ = _locate_tools(vision, tmp_path)
    store.use_screen("settings")

    outcome = await _locate(tools["mobile_locate"], "WLAN")

    assert outcome.is_error is False
    assert vision.calls == []
    assert "capture_png" not in store.calls
    result = LocateResult.model_validate(outcome.value)
    assert result.source == "tree"
    assert result.confidence == "confirmed"
    assert (result.x, result.y) == (890, 565)


async def test_vision_is_used_only_when_the_tree_has_no_match(tmp_path: Path) -> None:
    vision = _FakeVision(['{"x": 500, "y": 500}'])
    tools, store, _ = _locate_tools(vision, tmp_path)
    store.set_screen(foreground=None, nodes=[])

    outcome = await _locate(tools["mobile_locate"], "飞行模式")

    assert vision.calls and vision.calls[0]["description"] == "飞行模式"
    assert "capture_png" in store.calls
    # 没有任何节点可核对落点 → 明说"无法确认"，但不算工具失败。
    assert outcome.is_error is False
    assert LocateResult.model_validate(outcome.value).confidence == "unverified"


async def test_landing_on_a_different_control_is_reported_as_mismatch(tmp_path: Path) -> None:
    """阴性对照里真实发生过：问「飞行模式」，模型给的坐标落在「设置」上，且过了 hit_test。"""
    vision = _FakeVision(['{"x": 167, "y": 217}'])
    tools, store, _ = _locate_tools(vision, tmp_path)
    store.set_screen(
        foreground=None,
        nodes=[UiNode(index=0, text="设置", clickable=True, bounds=(60, 400, 300, 640))],
    )

    outcome = await _locate(tools["mobile_locate"], "飞行模式")

    assert outcome.is_error is True
    result = LocateResult.model_validate(outcome.value)
    assert result.confidence == "mismatch"
    assert result.landed_label == "设置"
    assert "不要用这个坐标点击" in outcome.content
    assert classify(outcome) is FailureKind.LOCATE_MISS


async def test_landing_on_a_full_screen_container_is_unverified_not_a_mismatch(
    tmp_path: Path,
) -> None:
    """真机实测：模型指对了状态栏的电池图标，落点却在一个铺满整屏的可点容器里。

    容器带文字的子节点都不盖住这个点，所以读不出落点文字——这是"核对不了"，
    不是"对不上"。判成 mismatch 会让 Agent 放弃一个其实正确的坐标。
    """
    vision = _FakeVision(['{"x": 875, "y": 19}'])
    tools, store, _ = _locate_tools(vision, tmp_path)
    store.set_screen(
        foreground=None,
        nodes=[
            UiNode(index=0, class_name="ScrollView", clickable=True, bounds=(0, 0, 1080, 2239)),
            UiNode(index=1, text="天气", bounds=(36, 188, 1044, 484)),
        ],
    )

    outcome = await _locate(tools["mobile_locate"], "屏幕右上角状态栏里的电池图标")

    assert outcome.is_error is False
    result = LocateResult.model_validate(outcome.value)
    assert result.confidence == "unverified"
    assert result.landed_label is None
    assert (result.x, result.y) == (945, 46)


async def test_abstention_is_not_an_error_of_the_tool_but_is_not_usable_either(
    tmp_path: Path,
) -> None:
    vision = _FakeVision(['{"x": -1, "y": -1}'])
    tools, store, _ = _locate_tools(vision, tmp_path)
    store.set_screen(foreground=None, nodes=[])

    outcome = await _locate(tools["mobile_locate"], "飞行模式")

    assert outcome.is_error is True
    result = LocateResult.model_validate(outcome.value)
    assert result.found is False
    assert result.parse_error is False
    assert "弃答" in outcome.content
    assert classify(outcome) is FailureKind.LOCATE_MISS


async def test_unparseable_output_is_a_different_failure_from_not_found(tmp_path: Path) -> None:
    """解析不出 → 下一步是换模型/加预算；没找到 → 下一步是换描述或让用户看屏。"""
    vision = _FakeVision(["图上好像没有这个东西"])
    tools, store, _ = _locate_tools(vision, tmp_path)
    store.set_screen(foreground=None, nodes=[])

    outcome = await _locate(tools["mobile_locate"], "飞行模式")

    assert outcome.is_error is True
    assert LocateResult.model_validate(outcome.value).parse_error is True
    assert classify(outcome) is FailureKind.MODEL_OUTPUT_INVALID


async def test_screenshot_is_saved_for_human_review(tmp_path: Path) -> None:
    vision = _FakeVision(['{"x": -1, "y": -1}'])
    tools, store, _ = _locate_tools(vision, tmp_path)
    store.set_screen(foreground=None, nodes=[])

    outcome = await _locate(tools["mobile_locate"], "飞行模式")

    result = LocateResult.model_validate(outcome.value)
    assert result.screenshot is not None
    # 引用路径是相对工作区的：模型拿到的是它能直接 read_file 的路径。
    assert (tmp_path / result.screenshot.path).exists()
    assert result.screenshot.width == 1080
