"""Mobile capability 的契约测试：用 `FakeMobileStore` 覆盖每一条失败分支。

守的是三件在真机上很难复现的事：

1. **不可达与超时是两种不同的下一步**（去插线 vs 等一会儿），不能被折叠成"失败了"；
2. **截图只给引用**，工具输出必须明说"图没给模型"，否则模型会描述一个它没看过的屏幕；
3. **观察文本有上限**，一屏 300 个节点的界面不能把上下文撑爆。

这些全部是离线测试。它证明的是"capability 层的行为对"，**不证明真机能跑**——
后者只能由 `test_mobile_adb.py` + 插上真机的人工验收给出。
"""

from __future__ import annotations

import errno
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from universal_agent.extensions.capabilities.contracts.types import (
    ActionStatus,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.worlds.mobile.providers.fake import FakeMobileStore
from universal_agent.extensions.worlds.mobile.resources.attachments import (
    MODEL_IMAGE_MAX_SIDE,
    AttachmentStore,
)
from universal_agent.extensions.worlds.mobile.resources.model import (
    ActionSnapshot,
    DeviceInfo,
    ForegroundApp,
    MobileSnapshot,
    ScreenshotRef,
    SwipeSnapshot,
    UiNode,
)
from universal_agent.extensions.worlds.mobile.services.caps import (
    BatchArgs,
    BatchKeyStep,
    BatchTapStep,
    KeyArgs,
    LaunchArgs,
    ListAppsArgs,
    MobileOpenArgs,
    NoArgs,
    ObserveArgs,
    ScreenshotArgs,
    ScrollToArgs,
    SetTextArgs,
    SwipeArgs,
    SwipePageArgs,
    TapArgs,
    TextArgs,
    WaitArgs,
    build_mobile_tools,
)
from universal_agent.security.policy.permission import DangerLevel


def _tools(
    store: FakeMobileStore | None = None, tmp_path: Path | None = None
) -> tuple[dict[str, ToolDefinition], FakeMobileStore]:
    attachments = (
        AttachmentStore(tmp_path / "attachments", workspace_root=tmp_path) if tmp_path else None
    )
    fake = store or FakeMobileStore(attachments=attachments)
    tools = build_mobile_tools(fake, simulated=True)
    return {tool.name: tool for tool in tools}, fake


# 只读工具里有两个带参数了（observe 可以附图、screenshot 可以附图），
# 所以"空参数调用"要按工具名挑模型，而不是一律 NoArgs。
_EMPTY_ARGS: dict[str, type] = {
    "mobile_observe": ObserveArgs,
    "mobile_screenshot": ScreenshotArgs,
}


async def _call(tool: ToolDefinition) -> ToolOutcome:
    empty = _EMPTY_ARGS.get(tool.name, NoArgs)()
    return await tool.handler(ToolContext(session_id="s_test", turn=0, step=0), empty)


def test_tools_are_scoped_to_mobile_world_with_expected_danger_levels() -> None:
    tools, _ = _tools()
    assert set(tools) == {
        "mobile_batch",
        "mobile_device_info",
        "mobile_list_devices",
        "mobile_current_app",
        "mobile_observe",
        "mobile_screenshot",
        "mobile_tap",
        "mobile_press_key",
        "mobile_input_text",
        "mobile_set_text",
        "mobile_clear_text",
        "mobile_list_apps",
        "mobile_launch_app",
        "mobile_swipe",
        "mobile_set_wheel",
        "mobile_scroll_to",
        "mobile_swipe_page",
        "mobile_open",
        "mobile_wait",
    }
    read_only = {
        "mobile_device_info",
        "mobile_list_devices",
        "mobile_current_app",
        "mobile_observe",
        "mobile_screenshot",
        "mobile_list_apps",
        # 等待不改设备状态：它只是轮询观察，用户可以随便等。
        "mobile_wait",
    }
    for name, tool in tools.items():
        assert tool.world == "mobile"
        # 写操作必须标 WRITE：只读模式靠这个等级拦人，不能靠工具名硬编码。
        expected = DangerLevel.READ if name in read_only else DangerLevel.WRITE
        assert tool.danger is expected


async def test_device_info_reports_model_resolution_and_connection() -> None:
    tools, _ = _tools()
    outcome = await _call(tools["mobile_device_info"])

    assert outcome.is_error is False
    assert "model=Pixel 7（模拟）" in outcome.content
    assert "resolution=1080x2400" in outcome.content
    assert "connection=usb" in outcome.content
    assert "state=device" in outcome.content
    # 假设备必须自曝身份，否则模型会对着样本数据描述用户的真手机。
    assert "模拟设备" in outcome.content
    assert DeviceInfo.model_validate(outcome.value).serial == "FAKE00000001"


async def test_observe_reports_foreground_and_nodes_with_bounds() -> None:
    tools, fake = _tools()
    fake.use_screen("settings")
    outcome = await _call(tools["mobile_observe"])

    assert "前台：com.android.settings/.Settings" in outcome.content
    assert "WLAN" in outcome.content
    assert "(760,520)-(1020,610)" in outcome.content
    assert "可点" in outcome.content
    assert "原始 143 个节点" in outcome.content
    snapshot = MobileSnapshot.model_validate(outcome.value)
    assert snapshot.foreground is not None
    assert snapshot.nodes[0].index == 0


async def test_observe_says_unknown_when_foreground_cannot_be_detected() -> None:
    tools, fake = _tools()
    fake.set_screen(foreground=None, nodes=[UiNode(index=0, text="锁屏")])
    outcome = await _call(tools["mobile_observe"])
    assert "前台：未知" in outcome.content
    assert "锁屏" in outcome.content


async def test_observe_marks_empty_screen_explicitly() -> None:
    tools, fake = _tools()
    fake.set_screen(
        foreground=ForegroundApp(package="com.netflix.mediaclient", activity=".Main"), nodes=[]
    )
    outcome = await _call(tools["mobile_observe"])
    assert "没有可读文本或可交互节点" in outcome.content


async def test_observe_text_is_capped_for_huge_screens() -> None:
    """300 个节点的界面必须只说前 40 个，并明确告诉模型"截断了"。"""
    tools, fake = _tools()
    nodes = [UiNode(index=i, text=f"项目{i}", bounds=(0, i, 100, i + 8)) for i in range(300)]
    fake.set_screen(
        foreground=ForegroundApp(package="com.tencent.mm", activity=".ui.LauncherUI"), nodes=nodes
    )
    outcome = await _call(tools["mobile_observe"])

    assert outcome.content.count("「项目") == 40
    assert "已截断" in outcome.content
    assert len(outcome.content) < 4_000


async def test_offline_device_returns_unreachable_not_failure() -> None:
    tools, fake = _tools()
    fake.set_offline()
    outcome = await _call(tools["mobile_observe"])

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.UNREACHABLE
    assert "FAKE00000001" in outcome.content


async def test_timeout_is_distinguished_from_unreachable() -> None:
    tools, fake = _tools()
    fake.set_timeout()
    outcome = await _call(tools["mobile_screenshot"])

    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.TIMEOUT


async def test_screenshot_saves_file_and_returns_reference_only(tmp_path: Path) -> None:
    tools, fake = _tools(tmp_path=tmp_path)
    outcome = await _call(tools["mobile_screenshot"])

    ref = ScreenshotRef.model_validate(outcome.value)
    assert ref.width == 1080
    assert ref.height == 2400
    assert not Path(ref.path).is_absolute()
    assert Path(ref.path).parent.name == "attachments"
    saved = tmp_path / ref.path
    assert saved.is_file()
    assert saved.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    # 关键：不能让模型以为自己看到了画面。
    assert "没有" in outcome.content and "发送给模型" in outcome.content
    # `screenshot` 现在复用 `capture_png`（视觉定位与落盘截图共用一条抓屏路径）。
    assert fake.calls == ["screenshot", "capture_png"]


async def test_screenshot_is_content_addressed(tmp_path: Path) -> None:
    """同样的画面保存两次应该指向同一个文件，而不是把磁盘塞满。"""
    store = FakeMobileStore(attachments=AttachmentStore(tmp_path / "a", workspace_root=tmp_path))
    tools = {tool.name: tool for tool in build_mobile_tools(store)}
    first = ScreenshotRef.model_validate((await _call(tools["mobile_screenshot"])).value)
    second = ScreenshotRef.model_validate((await _call(tools["mobile_screenshot"])).value)

    assert first.path == second.path
    assert first.sha256 == second.sha256
    assert len(list((tmp_path / "a").iterdir())) == 1


@pytest.mark.parametrize("fault", ["offline", "timeout"])
async def test_every_tool_maps_faults_consistently(fault: str) -> None:
    tools, fake = _tools()
    if fault == "offline":
        fake.set_offline()
    else:
        fake.set_timeout()
    # 每个工具都要有**合法参数**才能走到 store：参数不合法会在校验层就被拒，
    # 那样验的是 Pydantic 而不是"设备故障如何映射"。
    outcomes = [
        await _invoke(tool, _VALID_ARGS.get(name, NoArgs())) for name, tool in tools.items()
    ]
    assert all(item.is_error for item in outcomes)
    assert all(item.action is not None and not item.action.ok for item in outcomes)


# —— M1 写操作：判定必须结合前后状态与目标控件 ——


async def _invoke(tool: ToolDefinition, args: object) -> ToolOutcome:
    return await tool.handler(ToolContext(session_id="s_test", turn=0, step=0), args)


# 每个写工具的最小合法参数。键缺失的（只读工具）用 NoArgs。
_VALID_ARGS: dict[str, object] = {
    "mobile_batch": BatchArgs(steps=[BatchTapStep(x=180, y=520, intent="点一下")]),
    "mobile_tap": TapArgs(x=180, y=520),
    "mobile_press_key": KeyArgs(key="home"),
    "mobile_input_text": TextArgs(text="hello"),
    "mobile_set_text": SetTextArgs(text="hello"),
    "mobile_list_apps": ListAppsArgs(),
    "mobile_launch_app": LaunchArgs(package="com.android.settings"),
    "mobile_swipe": SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900),
    "mobile_scroll_to": ScrollToArgs(text="设置"),
    "mobile_swipe_page": SwipePageArgs(direction="up"),
    "mobile_open": MobileOpenArgs(uri="fake://demo"),
    # seconds=0 + 有 text：走"轮询等元素"那条路，一次 observe 就会拿到离线/超时故障。
    "mobile_wait": WaitArgs(text="设置", seconds=0.0),
    "mobile_observe": ObserveArgs(),
    "mobile_screenshot": ScreenshotArgs(),
}


async def test_tap_on_settings_icon_opens_settings() -> None:
    tools, _ = _tools()
    outcome = await _invoke(tools["mobile_tap"], TapArgs(x=180, y=520))

    assert outcome.is_error is False
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.SUCCEEDED
    value = ActionSnapshot.model_validate(outcome.value)
    assert value.verification == "confirmed"
    # 关键：报的是**动作之后重新抓的**屏幕，不是命令回显。
    assert value.snapshot.foreground is not None
    assert value.snapshot.foreground.package == "com.android.settings"
    assert "设置" in outcome.content


async def test_tap_by_node_matches_tap_by_center_coordinate() -> None:
    """按 [n] 编号点击，必须与直接点 bounds 中心得到同一个结论。

    编号 1 是「设置」，bounds=(60,400,300,640)，中心正好是 (180,520)。
    """
    tools, _ = _tools()
    by_node = await _invoke(tools["mobile_tap"], TapArgs(node=1))
    by_coord = await _invoke(tools["mobile_tap"], TapArgs(x=180, y=520))

    assert by_node.is_error is by_coord.is_error
    assert by_node.action is not None and by_coord.action is not None
    assert by_node.action.status == by_coord.action.status
    assert by_node.action.status is ActionStatus.SUCCEEDED
    # 回报里要说清点的是哪个节点，方便人回看日志。
    assert "节点 [1]" in by_node.content
    assert "设置" in by_node.content
    value = ActionSnapshot.model_validate(by_node.value)
    assert value.verification == "confirmed"
    assert value.snapshot.foreground is not None
    assert value.snapshot.foreground.package == "com.android.settings"


async def test_tap_by_node_uses_node_center_not_raw_coordinate() -> None:
    """给了 node 就忽略 x/y 之外的一切换算，中心点由 World 算。"""
    tools, fake = _tools()
    before = await fake.observe()
    node = before.nodes[1]
    assert node.bounds is not None
    x1, y1, x2, y2 = node.bounds
    expected = ((x1 + x2) // 2, (y1 + y2) // 2)

    await _invoke(tools["mobile_tap"], TapArgs(node=1))
    last_tap = [call for call in fake.calls if call.startswith("tap:")]
    assert last_tap, f"没有记录 tap 调用：{fake.calls}"
    assert last_tap[-1] == f"tap:{expected[0]},{expected[1]}"


async def test_tap_by_node_out_of_range_is_actionable() -> None:
    """编号来自上一次 observe；界面变了要重新看，不能静默点别处。"""
    tools, _ = _tools()
    outcome = await _invoke(tools["mobile_tap"], TapArgs(node=99))

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.FAILED
    assert "节点 [99] 不存在" in outcome.content
    assert "重新观察" in outcome.content


async def test_tap_by_node_without_bounds_is_refused() -> None:
    """没有 bounds 的节点算不出落点，宁可拒绝也不猜。"""
    tools, fake = _tools()
    fake.set_screen(
        foreground=fake.foreground,
        nodes=[
            UiNode(index=0, text="无边界", clickable=True, bounds=None),
        ],
    )
    outcome = await _invoke(tools["mobile_tap"], TapArgs(node=0))

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.FAILED
    assert "没有 bounds" in outcome.content


async def test_tap_requires_node_or_both_coordinates() -> None:
    """参数层就挡住半截坐标，别让模型传 x 不传 y。"""
    with pytest.raises(ValidationError):
        TapArgs(x=10)
    with pytest.raises(ValidationError):
        TapArgs()
    # 两种合法形态都要能构造。
    assert TapArgs(node=0).node == 0
    assert TapArgs(x=10, y=20).x == 10


async def test_tap_on_control_without_effect_is_mismatch() -> None:
    """「相册」图标可点但没有跳转：这是明确的异常信号，不能报成功。"""
    tools, _ = _tools()
    outcome = await _invoke(tools["mobile_tap"], TapArgs(x=480, y=520))

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.MISMATCH
    assert outcome.action.observed is not None
    assert outcome.action.observed["verification"] == "no_effect"
    assert "相册" in outcome.content
    assert "不要直接重发" in outcome.content


async def test_tap_on_blank_area_succeeds_and_says_why() -> None:
    tools, _ = _tools()
    outcome = await _invoke(tools["mobile_tap"], TapArgs(x=1000, y=2200))

    assert outcome.is_error is False
    value = ActionSnapshot.model_validate(outcome.value)
    assert value.verification == "inert_target"
    assert "没有可交互控件" in outcome.content


async def test_tap_out_of_bounds_is_rejected_with_real_resolution() -> None:
    tools, _ = _tools()
    outcome = await _invoke(tools["mobile_tap"], TapArgs(x=2000, y=100))

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.FAILED
    assert "1080x2400" in outcome.content


async def test_tap_without_known_resolution_refuses_to_guess() -> None:
    tools, fake = _tools()
    fake._info = fake._info.model_copy(update={"width": None, "height": None})
    outcome = await _invoke(tools["mobile_tap"], TapArgs(x=10, y=10))

    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.FAILED
    assert "无法确定屏幕分辨率" in outcome.content


async def test_press_home_reaches_launcher() -> None:
    tools, fake = _tools()
    fake.use_screen("settings")
    outcome = await _invoke(tools["mobile_press_key"], KeyArgs(key="home"))

    assert outcome.is_error is False
    value = ActionSnapshot.model_validate(outcome.value)
    assert value.verification == "reached"
    assert value.snapshot.foreground is not None
    assert value.snapshot.foreground.package == "com.fake.launcher"


async def test_press_home_when_already_home_is_already_satisfied() -> None:
    tools, _ = _tools()
    outcome = await _invoke(tools["mobile_press_key"], KeyArgs(key="home"))

    value = ActionSnapshot.model_validate(outcome.value)
    assert outcome.is_error is False
    assert value.verification == "already_satisfied"


async def test_press_back_returns_to_launcher() -> None:
    tools, fake = _tools()
    # 用点击进入设置：返回栈里才有桌面可回。直接 use_screen 是"瞬移"，没有历史。
    await fake.tap(180, 520)
    assert fake.foreground is not None and fake.foreground.package == "com.android.settings"
    outcome = await _invoke(tools["mobile_press_key"], KeyArgs(key="back"))

    value = ActionSnapshot.model_validate(outcome.value)
    assert outcome.is_error is False
    assert value.verification == "confirmed"
    assert value.snapshot.foreground is not None
    assert value.snapshot.foreground.package == "com.fake.launcher"


async def test_press_back_on_launcher_is_already_satisfied() -> None:
    tools, _ = _tools()
    outcome = await _invoke(tools["mobile_press_key"], KeyArgs(key="back"))

    value = ActionSnapshot.model_validate(outcome.value)
    assert outcome.is_error is False
    assert value.verification == "already_satisfied"


async def test_home_without_launcher_name_reports_insufficient_not_failure() -> None:
    """拿不到桌面组件 + 界面没变化：只能说"无法确认"，不能说"失败"。"""

    class _NoHome(FakeMobileStore):
        async def home_component(self) -> str | None:
            return None

        async def press_key(self, key: object) -> None:  # type: ignore[override]
            self.calls.append(f"key:{key}")  # 模拟"按了但界面没动"

    store = _NoHome()
    store.use_screen("settings")
    tools = {tool.name: tool for tool in build_mobile_tools(store)}
    outcome = await _invoke(tools["mobile_press_key"], KeyArgs(key="home"))

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.MISMATCH
    assert outcome.action.observed is not None
    assert outcome.action.observed["verification"] == "insufficient"
    assert "无法确认" in outcome.content
    assert "失败" not in outcome.content


async def test_write_tools_map_disconnect_to_unreachable() -> None:
    tools, fake = _tools()
    fake.set_offline()
    for name, args in (
        ("mobile_tap", TapArgs(x=10, y=10)),
        ("mobile_press_key", KeyArgs(key="back")),
    ):
        outcome = await _invoke(tools[name], args)
        assert outcome.action is not None
        assert outcome.action.status is ActionStatus.UNREACHABLE


async def test_write_tools_map_timeout() -> None:
    tools, fake = _tools()
    fake.set_timeout()
    outcome = await _invoke(tools["mobile_tap"], TapArgs(x=180, y=520))
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.TIMEOUT


def test_tap_arguments_reject_command_like_input() -> None:
    """坐标是 int：`"540; reboot"` 在参数层就被拒绝，进不到执行层。"""
    with pytest.raises(ValidationError):
        TapArgs.model_validate({"x": "540; reboot", "y": 100})


# —— M1 第二阶段：swipe 的三轴 ——


async def test_swipe_up_reports_three_separate_axes() -> None:
    """送达 / 位移 / 结论必须分开写：揉成一句"成功"，模型就分不清"没动"与"测不出"。"""
    tools, fake = _tools()
    fake.use_screen("list")
    outcome = await _invoke(
        tools["mobile_swipe"], SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900)
    )

    assert outcome.is_error is False
    assert outcome.action is not None and outcome.action.status is ActionStatus.SUCCEEDED
    value = SwipeSnapshot.model_validate(outcome.value)
    assert value.verification == "confirmed"
    assert value.stable is True
    assert value.movement.measurable is True
    assert value.movement.moved is True
    assert value.movement.px == -200
    assert value.movement.direction == "up"
    # 快照必须是**动作之后**的屏幕：滚过一页，第一行应该是"项目2"。
    assert value.snapshot.nodes[1].text == "项目2"
    assert "① 送达：已送达" in outcome.content
    assert "② 位移：测得内容上移 200px" in outcome.content
    assert "③ 结论：" in outcome.content
    assert "界面已静止" in outcome.content


async def test_swipe_at_list_end_is_no_movement_but_not_failure() -> None:
    tools, fake = _tools()
    fake.use_screen("list")
    fake.set_scroll_behavior("none")
    outcome = await _invoke(
        tools["mobile_swipe"], SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900)
    )

    assert outcome.is_error is True
    assert outcome.action is not None and outcome.action.status is ActionStatus.MISMATCH
    value = SwipeSnapshot.model_validate(outcome.value)
    assert value.verification == "no_movement"
    # 关键区分：这次**测过**（可匹配节点够），所以 px 是 0 而不是"未知"。
    assert value.movement.measurable is True
    assert value.movement.px == 0
    assert "边界" in outcome.content
    assert "失败" not in outcome.content


async def test_swipe_on_image_grid_says_unmeasurable_not_zero_movement() -> None:
    """图片网格：整屏只有容器，没有可比较的文字节点 → 只能说"测不出"。"""
    tools, fake = _tools()
    fake.set_screen(
        foreground=ForegroundApp(package="com.android.gallery3d", activity=".Gallery"),
        nodes=[
            UiNode(
                index=0,
                class_name="androidx.recyclerview.widget.RecyclerView",
                scrollable=True,
                bounds=(0, 240, 1080, 2100),
            )
        ],
    )
    outcome = await _invoke(
        tools["mobile_swipe"], SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900)
    )

    assert outcome.is_error is True
    value = SwipeSnapshot.model_validate(outcome.value)
    assert value.verification == "insufficient_evidence"
    assert value.movement.measurable is False
    assert value.movement.moved is False
    assert "无法测量" in outcome.content
    assert "mobile_screenshot" in outcome.content
    assert "失败" not in outcome.content


async def test_swipe_with_unsettled_screen_gives_up_the_conclusion() -> None:
    tools, fake = _tools()
    fake.use_screen("list")
    fake.set_unstable()
    outcome = await _invoke(
        tools["mobile_swipe"], SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900)
    )

    value = SwipeSnapshot.model_validate(outcome.value)
    assert value.stable is False
    assert value.verification == "insufficient_evidence"
    assert "未静止" in outcome.content


async def test_swipe_too_short_never_reaches_the_device() -> None:
    """10px 的一划更接近点击，可能误触控件：拦在服务端，设备一次都不碰。"""
    tools, fake = _tools()
    outcome = await _invoke(
        tools["mobile_swipe"], SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=1790)
    )

    assert outcome.action is not None and outcome.action.status is ActionStatus.FAILED
    assert "60px" in outcome.content
    assert not any(call.startswith("swipe:") for call in fake.calls)


async def test_swipe_endpoint_out_of_bounds_names_the_resolution() -> None:
    tools, _ = _tools()
    outcome = await _invoke(
        tools["mobile_swipe"], SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=3000)
    )

    assert outcome.action is not None and outcome.action.status is ActionStatus.FAILED
    assert "1080x2400" in outcome.content
    assert "终点" in outcome.content


async def test_swipe_without_known_resolution_refuses_to_guess() -> None:
    tools, fake = _tools()
    fake._info = fake._info.model_copy(update={"width": None, "height": None})
    outcome = await _invoke(
        tools["mobile_swipe"], SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900)
    )

    assert outcome.action is not None and outcome.action.status is ActionStatus.FAILED
    assert "无法确定屏幕分辨率" in outcome.content


@pytest.mark.parametrize(
    ("start", "band"),
    [
        ((540, 10), "顶部状态栏"),
        ((540, 2395), "底部导航"),
        ((5, 1200), "左侧边缘"),
        ((1075, 1200), "右侧边缘"),
    ],
)
async def test_swipe_starting_in_system_gesture_zone_is_rejected(
    start: tuple[int, int], band: str
) -> None:
    """四边都要查。漏掉底部的话，一次上划会直接把用户带回桌面，而且不可逆。"""
    tools, fake = _tools()
    outcome = await _invoke(
        tools["mobile_swipe"],
        SwipeArgs(start_x=start[0], start_y=start[1], end_x=540, end_y=900),
    )

    assert outcome.action is not None and outcome.action.status is ActionStatus.FAILED
    assert band in outcome.content
    assert "内容区" in outcome.content
    assert not any(call.startswith("swipe:") for call in fake.calls)


async def test_unknown_density_uses_a_conservative_band() -> None:
    """density 拿不到时按 4x 折算：y=80 在 420dpi 下本来能过，保守策略必须拒。"""
    tools, fake = _tools()
    fake._info = fake._info.model_copy(update={"density": None})
    outcome = await _invoke(
        tools["mobile_swipe"], SwipeArgs(start_x=540, start_y=80, end_x=540, end_y=1200)
    )

    assert outcome.action is not None and outcome.action.status is ActionStatus.FAILED
    assert "4x" in outcome.content


async def test_swipe_maps_disconnect_and_timeout() -> None:
    tools, fake = _tools()
    fake.set_offline()
    offline = await _invoke(
        tools["mobile_swipe"], SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900)
    )
    assert offline.action is not None and offline.action.status is ActionStatus.UNREACHABLE

    fake.set_offline(False)
    fake.set_timeout()
    timeout = await _invoke(
        tools["mobile_swipe"], SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900)
    )
    assert timeout.action is not None and timeout.action.status is ActionStatus.TIMEOUT


def test_swipe_arguments_reject_bad_values() -> None:
    with pytest.raises(ValidationError):
        SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900, duration_ms=50)
    with pytest.raises(ValidationError):
        SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900, duration_ms=5000)
    with pytest.raises(ValidationError):
        SwipeArgs.model_validate(
            {"start_x": "540; reboot", "start_y": 1800, "end_x": 540, "end_y": 900}
        )
    # 浮点坐标也不行：input swipe 只接受整数像素。
    with pytest.raises(ValidationError):
        SwipeArgs.model_validate({"start_x": 540.5, "start_y": 1800, "end_x": 540, "end_y": 900})


# —— 看不见就不点：熄屏 / 变暗 / 停在锁屏 ——
#
# 这一组的来源是真机实测（小米平板 5 / MIUI）：锁屏唤醒后不碰它，约第 7 秒屏幕开始
# 变暗，uiautomator 立刻只剩 SystemUI 的两个遮罩节点——退出码还是 0。以前的文案把这种
# 空树猜成"可能是纯图形界面、视频、或锁屏"，而那一刻屏幕其实是锁屏/正在熄灭。


def _dark(fake: FakeMobileStore, *, keyguard: bool = False) -> None:
    """把假手机按真机熄屏时的样子摆好：节点只剩遮罩壳，屏幕报熄灭。"""
    fake.set_screen(foreground=None, nodes=[], total_nodes=3)
    fake.set_screen_state(screen="off", keyguard=keyguard)


async def test_observe_on_a_dark_screen_names_the_screen_not_the_content() -> None:
    tools, fake = _tools()
    _dark(fake, keyguard=True)
    outcome = await _call(tools["mobile_observe"])

    assert "锁屏显示中，屏幕已熄灭" in outcome.content
    assert "不代表屏幕上没有内容" in outcome.content
    # 旧文案里的三个猜测不能再出现：它们都不是量出来的。
    assert "纯图形界面" not in outcome.content
    assert "视频" not in outcome.content


async def test_observe_on_a_lit_empty_screen_does_not_pretend_the_screen_is_off() -> None:
    tools, fake = _tools()
    fake.set_screen(
        foreground=ForegroundApp(package="com.netflix.mediaclient", activity=".Main"), nodes=[]
    )
    outcome = await _call(tools["mobile_observe"])

    assert "屏幕亮着" in outcome.content
    assert "自绘界面" in outcome.content
    # 空树时最直接的办法是把画面给模型看，而不是让它去猜或者去盲点。
    assert "attach_image=true" in outcome.content
    assert "熄" not in outcome.content


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("mobile_tap", TapArgs(x=180, y=520)),
        ("mobile_swipe", SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900)),
        ("mobile_input_text", TextArgs(text="hello")),
        ("mobile_clear_text", NoArgs()),
    ],
)
async def test_actions_that_need_the_screen_refuse_while_it_is_dark(
    name: str, args: object
) -> None:
    """熄屏时点击/滑动/输入要么点错位置、要么无从验证——一律不发，设备不被触碰。

    输入这一类还多一层：锁屏的密码框也是输入框，而空树让敏感特征无从匹配。
    """
    tools, fake = _tools()
    _dark(fake)

    outcome = await _invoke(tools[name], args)

    assert outcome.is_error is True
    assert outcome.action is not None and outcome.action.status is ActionStatus.FAILED
    assert "没有执行" in outcome.content
    assert "屏幕已熄灭" in outcome.content
    assert "不要重发" in outcome.content
    # 除了观察（以及输入前那一次"设备支不支持中文"的询问），没有任何写动作。
    assert all(call in {"observe", "unicode_text_supported"} for call in fake.calls)


async def test_tap_refuses_on_a_locked_screen_even_though_it_is_lit() -> None:
    """亮着但停在锁屏：控件树里是锁屏而不是应用，同样看不见要点的东西。"""
    tools, fake = _tools()
    fake.set_screen_state(screen="on", keyguard=True)

    outcome = await _invoke(tools["mobile_tap"], TapArgs(x=180, y=520))

    assert outcome.is_error is True
    assert "锁屏显示中" in outcome.content
    assert fake.calls == ["observe"]


async def test_home_key_still_runs_on_a_dark_screen_and_reports_what_the_user_sees() -> None:
    """按键是发给系统的，不依赖看见界面；动作照做，但结论里要带上屏幕状态。"""
    tools, fake = _tools()
    fake.use_screen("home")
    fake.set_screen(foreground=fake.foreground, nodes=[], total_nodes=3)
    fake.set_screen_state(screen="off", keyguard=True)

    outcome = await _invoke(tools["mobile_press_key"], KeyArgs(key="home"))

    value = ActionSnapshot.model_validate(outcome.value)
    assert outcome.is_error is False
    # 前台来自 dumpsys，熄屏不影响它的可信度。
    assert value.verification == "already_satisfied"
    assert "锁屏显示中，屏幕已熄灭" in outcome.content


class _ScreenGoesDarkAfterAction(FakeMobileStore):
    """动作做完了屏幕才熄灭：熄屏前最后一下操作的真实后果。"""

    async def _go_dark(self) -> None:
        self.set_screen(foreground=None, nodes=[], total_nodes=3)
        self.set_screen_state(screen="off")

    async def tap(self, x: int, y: int) -> None:
        await super().tap(x, y)
        await self._go_dark()

    async def clear_text(self) -> None:
        await super().clear_text()
        await self._go_dark()

    async def input_text(self, text: str) -> None:
        await super().input_text(text)
        await self._go_dark()


async def test_tap_is_not_confirmed_by_the_screen_turning_off() -> None:
    """满树变空壳不是"页面内容发生变化"，是屏幕灭了。"""
    store = _ScreenGoesDarkAfterAction()
    tools = {tool.name: tool for tool in build_mobile_tools(store)}

    outcome = await _invoke(tools["mobile_tap"], TapArgs(x=180, y=520))

    value = ActionSnapshot.model_validate(outcome.value)
    assert outcome.is_error is True
    assert value.verification == "insufficient"
    assert value.evidence == "screen_not_visible"
    assert "屏幕已熄灭" in outcome.content
    assert "无法确认" in outcome.content


async def test_clear_text_is_not_confirmed_by_the_screen_turning_off() -> None:
    """不做这道门，会得到一个假成功：熄屏时输入框读出来是空的，判据以为"已清空"。"""
    store = _ScreenGoesDarkAfterAction(unicode_text=True)
    store.use_screen("settings")
    tools = {tool.name: tool for tool in build_mobile_tools(store)}

    outcome = await _invoke(tools["mobile_clear_text"], NoArgs())

    value = ActionSnapshot.model_validate(outcome.value)
    assert outcome.is_error is True
    assert value.verification == "insufficient"
    assert "已清空" not in outcome.content
    assert "屏幕已熄灭" in outcome.content


async def test_set_text_replaces_the_leftover_text_after_tapping_the_field() -> None:
    """搜索框留着上次的字时，一次调用就替换掉——不必由模型判断那行字是不是内容。

    守的是三件事：① 先点框（虚影的成因就是焦点不在框上）；② 清空真的发了；
    ③ 最后框里是**正好**这段字，而不是「旧内容+新内容」。
    """
    tools, fake = _tools()
    fake.use_screen("settings")
    fake.unicode_text = True

    outcome = await _invoke(tools["mobile_set_text"], SetTextArgs(text="hello", field="搜索设置"))

    value = ActionSnapshot.model_validate(outcome.value)
    assert outcome.is_error is False
    assert value.verification == "confirmed"
    assert value.evidence == "field_replaced"
    assert any(call.startswith("tap:") for call in fake.calls)
    assert "clear_text" in fake.calls
    assert "input_text:hello" in fake.calls
    # 顺序必须是"点框 → 清空 → 输入"：先清空时框还没焦点，命令会静默落空。
    ordered = [call for call in fake.calls if call.startswith(("tap:", "clear_text", "input_text"))]
    assert [call.split(":")[0] for call in ordered][-3:] == ["tap", "clear_text", "input_text"]


async def test_set_text_refuses_to_touch_a_payment_screen() -> None:
    """填字也是往别人的框里写：交易页上一步都不做，设备不被触碰。"""
    tools, fake = _tools()
    fake.set_screen(
        foreground=fake.foreground,
        nodes=[
            UiNode(
                index=0,
                text="确认支付",
                class_name="android.widget.Button",
                clickable=True,
                bounds=(60, 2000, 1020, 2120),
            ),
        ],
    )
    fake.unicode_text = True

    outcome = await _invoke(tools["mobile_set_text"], SetTextArgs(text="hello"))

    assert outcome.is_error is True
    assert "已拒绝执行" in outcome.content
    assert all(not call.startswith(("tap:", "clear_text", "input_text")) for call in fake.calls)


async def test_input_text_is_not_judged_by_occurrences_once_the_screen_is_dark() -> None:
    store = _ScreenGoesDarkAfterAction(unicode_text=True)
    store.use_screen("settings")
    tools = {tool.name: tool for tool in build_mobile_tools(store)}

    outcome = await _invoke(tools["mobile_input_text"], TextArgs(text="hello"))

    value = ActionSnapshot.model_validate(outcome.value)
    assert outcome.is_error is True
    assert value.verification == "insufficient"
    # 不是"焦点不在输入框"，也不是"没输入"——是看不见。
    assert "焦点" not in outcome.content
    assert "屏幕已熄灭" in outcome.content


# —————————————————————————— 语义定位（tap by text / resource_id） ——————————————————————————


async def test_tap_by_text_lands_on_the_same_point_as_by_node() -> None:
    """按文字点必须落到与按编号点相同的中心点。

    这是 tap 的主路：编号来自最近一次 observe，界面一变就整体后移；而「设置」「添加」
    这些字是模型真正记得住的东西。定位由 World 在树里做，模型不参与算坐标。
    """
    tools, fake = _tools()
    before = await fake.observe()
    node = before.nodes[1]
    assert node.bounds is not None
    x1, y1, x2, y2 = node.bounds
    expected = ((x1 + x2) // 2, (y1 + y2) // 2)

    outcome = await _invoke(tools["mobile_tap"], TapArgs(text=node.text))

    last_tap = [call for call in fake.calls if call.startswith("tap:")]
    assert last_tap[-1] == f"tap:{expected[0]},{expected[1]}"
    assert node.text in outcome.content


async def test_tap_by_resource_id_finds_an_icon_without_text() -> None:
    """图标按钮 text 与 desc 都是空的，只有 resource_id——文字那条路必然落空。

    id 是开发时写进布局的，改版也很少动，是三条语义定位里最稳的一条。
    """
    tools, fake = _tools()
    fake.set_screen(
        foreground=fake.foreground,
        nodes=[
            UiNode(
                index=0,
                resource_id="com.example:id/send_btn",
                clickable=True,
                bounds=(800, 2000, 1000, 2100),
            ),
        ],
    )

    await _invoke(tools["mobile_tap"], TapArgs(resource_id="send_btn"))

    last_tap = [call for call in fake.calls if call.startswith("tap:")]
    assert last_tap[-1] == "tap:900,2050"


async def test_tap_by_missing_text_refuses_instead_of_aiming_at_coordinates() -> None:
    """找不到就如实说找不到，并明确禁止"改成坐标盲点"。

    这正是上一轮那个 (1080,600) 盲点的起点：模型猜了个坐标，于是点在一个
    自己完全不知道的地方，然后把"屏幕变了"当成成功。
    """
    tools, _ = _tools()
    outcome = await _invoke(tools["mobile_tap"], TapArgs(text="不存在的按钮"))

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.FAILED
    assert "没有能对上" in outcome.content
    assert "不要" in outcome.content and "坐标" in outcome.content


async def test_tap_by_missing_resource_id_reports_the_id_it_looked_for() -> None:
    tools, _ = _tools()
    outcome = await _invoke(tools["mobile_tap"], TapArgs(resource_id="nope_btn"))

    assert outcome.is_error is True
    assert "nope_btn" in outcome.content


async def test_tap_weak_match_is_downgraded_in_the_report() -> None:
    """查「浏览器」，树里唯一含这三个字的是桌面提示语。

    坐标仍然给（它可能就是目标），但**结论必须降级**：真机上不降级时，模型会把
    「浏览器双指上滑即可展示服务卡片」当成浏览器图标，还回报 confirmed。
    """
    tools, fake = _tools()
    fake.set_screen(
        foreground=fake.foreground,
        nodes=[
            UiNode(
                index=0,
                text="浏览器双指上滑即可展示服务卡片",
                clickable=True,
                bounds=(100, 300, 900, 400),
            ),
        ],
    )

    outcome = await _invoke(tools["mobile_tap"], TapArgs(text="浏览器"))

    assert "弱命中" in outcome.content
    assert "提示语" in outcome.content


async def test_tap_args_accept_semantic_targets_without_coordinates() -> None:
    """参数层要允许纯语义目标；旧的"必须 node 或 x+y"规则会把它挡在门外。"""
    assert TapArgs(text="添加").text == "添加"
    assert TapArgs(resource_id="send_btn").resource_id == "send_btn"
    # 一个目标都不给仍然要报错。
    with pytest.raises(ValidationError):
        TapArgs()


# ——— 附图：把画面本身给模型看（P3 的另一半）———
#
# 控件树能说清"有什么"，说不清"长什么样"。自绘界面、WebView、弹窗、纯图标网格
# 这些场景里，模型需要的恰恰是后者——所以 observe/screenshot 要能把截图**发给模型**，
# 而不是只存一个路径（旧行为）或让另一个小模型转述（自动汇流）。
#
# 三个必须守住的点：开关关着时不发（一张图 100~200KB，9B 本地模型首 token 会明显变慢；
# 开关打开后的默认见下面"默认带图"一节）；发了必须说清缩放比（否则模型拿图上的像素当屏幕
# 坐标点下去）；发不了必须说明原因（模型以为自己看过画面时会描述一个它没见过的界面）。


def _pillow_or_skip() -> None:
    pytest.importorskip("PIL", reason="附图需要 Pillow 压缩截图")


def _tools_with_attachments(tmp_path: Path) -> tuple[dict[str, ToolDefinition], FakeMobileStore]:
    attachments = AttachmentStore(tmp_path / "attachments", workspace_root=tmp_path)
    fake = FakeMobileStore(attachments=attachments)
    tools = build_mobile_tools(fake, simulated=True, attachments=attachments)
    return {tool.name: tool for tool in tools}, fake


async def test_observe_sends_no_picture_by_default(tmp_path: Path) -> None:
    tools, _ = _tools_with_attachments(tmp_path)

    outcome = await _invoke(tools["mobile_observe"], ObserveArgs())

    assert outcome.images == []
    assert "附图" not in outcome.content


async def test_observe_can_attach_the_screen(tmp_path: Path) -> None:
    _pillow_or_skip()
    tools, _ = _tools_with_attachments(tmp_path)

    outcome = await _invoke(tools["mobile_observe"], ObserveArgs(attach_image=True))

    assert len(outcome.images) == 1
    image = outcome.images[0]
    assert image.media_type == "image/jpeg"
    saved = Path(image.path)
    # 测试里的一次 stat，不值得为它套 to_thread。
    assert saved.is_file(), "附图必须真的落盘，否则适配器读不到"  # noqa: ASYNC240
    assert saved.suffix == ".jpg"
    # 压缩真的发生了：1080x2400 的 PNG 压成长边 MODEL_IMAGE_MAX_SIDE 的 JPEG。
    assert saved.stat().st_size < 200 * 1024  # noqa: ASYNC240


async def test_attached_picture_warns_about_the_scale(tmp_path: Path) -> None:
    """图上像素 ≠ 屏幕像素。不写这句，模型会把缩略图坐标直接喂给 tap。"""
    _pillow_or_skip()
    tools, _ = _tools_with_attachments(tmp_path)

    outcome = await _invoke(tools["mobile_observe"], ObserveArgs(attach_image=True))

    assert "不要把图上的像素当屏幕坐标" in outcome.content
    assert "1080x2400" in outcome.content


async def test_observe_without_attachment_store_says_why_there_is_no_picture() -> None:
    """发不了图要**说出来**：静默不发，模型会以为自己已经看过这一屏。"""
    tools, _ = _tools()

    outcome = await _invoke(tools["mobile_observe"], ObserveArgs(attach_image=True))

    assert outcome.images == []
    assert "没有附图" in outcome.content


async def test_screenshot_attach_keeps_the_png_archive_and_sends_a_smaller_copy(
    tmp_path: Path,
) -> None:
    _pillow_or_skip()
    tools, _ = _tools_with_attachments(tmp_path)

    outcome = await _invoke(tools["mobile_screenshot"], ScreenshotArgs(attach=True))

    assert len(outcome.images) == 1
    archive = Path(outcome.value["path"])  # type: ignore[index]
    assert str(archive).endswith(".png"), "存档必须是原图：人要能看清每个像素"
    assert Path(outcome.images[0].path).suffix == ".jpg"


async def test_screenshot_without_attach_still_says_the_picture_was_not_sent(
    tmp_path: Path,
) -> None:
    tools, _ = _tools_with_attachments(tmp_path)

    outcome = await _invoke(tools["mobile_screenshot"], ScreenshotArgs())

    assert outcome.images == []
    assert "没有**发送给模型" in outcome.content


# ——— 默认带图：开关打开（`UA_LLM_IMAGES=1`）时，画面与控件树并行 ———
#
# 开关交给模型的时候它从来不开：真机一个会话 31 次工具调用，attach_image 用了 0 次；
# 而没有图的同一个模型会**编**出屏幕上的时间和电量。所以改成由配置决定——
# 打开时每次观察都带图，动作判定没能确认时再附一张"动作后的屏幕"。
#
# 四条边界：看不见界面时不附（黑图没有信息量）；判定成功时不附（文字已经说清）；
# 显式 attach_image=false 永远优先于默认；附不了必须说出来。


def _view_tools(tmp_path: Path) -> tuple[dict[str, ToolDefinition], FakeMobileStore]:
    """开关打开时的装配（对应 `UA_LLM_IMAGES=1`）。"""
    attachments = AttachmentStore(tmp_path / "attachments", workspace_root=tmp_path)
    fake = FakeMobileStore(attachments=attachments)
    tools = build_mobile_tools(fake, simulated=True, attachments=attachments, view_by_default=True)
    return {tool.name: tool for tool in tools}, fake


async def test_observe_attaches_the_screen_by_default_when_the_switch_is_on(
    tmp_path: Path,
) -> None:
    _pillow_or_skip()
    tools, fake = _view_tools(tmp_path)

    outcome = await _invoke(tools["mobile_observe"], ObserveArgs())

    assert len(outcome.images) == 1
    assert Path(outcome.images[0].path).suffix == ".jpg"
    assert "附图" in outcome.content
    # 长边压到 MODEL_IMAGE_MAX_SIDE：假设备是 1080x2400，等比缩小后是 720x1600。
    assert f"图是 {1080 * MODEL_IMAGE_MAX_SIDE // 2400}x{MODEL_IMAGE_MAX_SIDE}" in outcome.content
    assert "不要把图上的像素当屏幕坐标" in outcome.content
    # 控件树照常在：图是第二条通道，不是替代。
    assert "设置" in outcome.content
    assert "capture_png" in fake.calls


async def test_observe_description_tells_the_model_to_tap_by_tree_not_by_picture() -> None:
    """开关打开后，描述不能再叫模型"自己加 attach_image"，也不能让它照图算坐标。"""
    tools = build_mobile_tools(FakeMobileStore(), simulated=True, view_by_default=True)
    description = {tool.name: tool for tool in tools}["mobile_observe"].description

    assert "attach_image=true" not in description
    assert "attach_image=false" in description, "只要文字时得知道怎么关"
    assert "一律用节点编号或文字" in description


async def test_observe_does_not_attach_a_screen_that_is_off(tmp_path: Path) -> None:
    _pillow_or_skip()
    tools, fake = _view_tools(tmp_path)
    fake.set_screen_state(screen="off")

    outcome = await _invoke(tools["mobile_observe"], ObserveArgs())

    assert outcome.images == []
    assert "capture_png" not in fake.calls, "熄屏时连截屏都不该发：那张图和空树一样"
    assert "没有附图" in outcome.content


async def test_attach_image_false_beats_the_default(tmp_path: Path) -> None:
    _pillow_or_skip()
    tools, fake = _view_tools(tmp_path)

    outcome = await _invoke(tools["mobile_observe"], ObserveArgs(attach_image=False))

    assert outcome.images == []
    assert "capture_png" not in fake.calls
    assert "设置" in outcome.content, "关的只是图，控件树照常给"


async def test_failed_action_attaches_the_screen_after_it(tmp_path: Path) -> None:
    _pillow_or_skip()
    tools, fake = _view_tools(tmp_path)

    # 「相册」可点但点了没反应：判定落不到成功。
    outcome = await _invoke(tools["mobile_tap"], TapArgs(text="相册"))

    assert outcome.is_error
    assert len(outcome.images) == 1
    assert outcome.images[0].caption == "动作后的屏幕"
    assert "动作后的屏幕" in outcome.content
    assert "先看附图再决定下一步" in outcome.content
    assert fake.calls.index("capture_png") > fake.calls.index("tap:480,520"), (
        "附的必须是动作**之后**的那一屏"
    )


async def test_successful_action_does_not_attach_a_screen(tmp_path: Path) -> None:
    _pillow_or_skip()
    tools, fake = _view_tools(tmp_path)

    outcome = await _invoke(tools["mobile_tap"], TapArgs(text="设置"))

    assert not outcome.is_error
    assert outcome.images == []
    assert "capture_png" not in fake.calls, "判定成功时文字已经说清了发生了什么"


async def test_failed_action_attaches_nothing_when_the_switch_is_off(tmp_path: Path) -> None:
    tools, fake = _tools_with_attachments(tmp_path)

    outcome = await _invoke(tools["mobile_tap"], TapArgs(text="相册"))

    assert outcome.is_error
    assert outcome.images == []
    assert "capture_png" not in fake.calls
    assert "先看当前屏幕再决定下一步" in outcome.content


# 每个会附图的写工具各给一条"判定不成功"的用例：漏接一个 handler，
# 那个工具失败时模型就只能读到一句"没有可验证的结果"。
_NOT_OK_CASES: list[tuple[str, object, str]] = [
    # 可点但点了没反应。
    ("mobile_tap", TapArgs(text="相册"), "home"),
    # 已经在最后一页，再滑不动（列表边界）。
    ("mobile_swipe", SwipeArgs(start_x=540, start_y=1800, end_x=540, end_y=900), "list:last"),
    # 屏幕上没有输入框，文字丢了。
    ("mobile_input_text", TextArgs(text="hello"), "home"),
    ("mobile_clear_text", NoArgs(), "home"),
    # 点不到输入框、又填不进字。
    ("mobile_set_text", SetTextArgs(text="hello"), "home"),
    # 按下回车，界面没有任何可见变化。
    ("mobile_press_key", KeyArgs(key="enter"), "home"),
    # 冷启动还没完成：命令送达了，前台没变。
    ("mobile_launch_app", LaunchArgs(package="com.android.settings"), "launch:cold"),
]


@pytest.mark.parametrize(("tool_name", "args", "screen"), _NOT_OK_CASES)
async def test_every_write_tool_attaches_the_screen_when_its_verdict_is_not_ok(
    tmp_path: Path,
    tool_name: str,
    args: object,
    screen: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pillow_or_skip()
    tools, fake = _view_tools(tmp_path)
    # 让"清空输入框"能真的发到设备上，而不是在输入法这一步就被拒（被拒时没有动作后的屏幕）。
    fake.unicode_text = True
    if screen == "list:last":
        fake.use_screen("list")
        fake.use_page(2)
    elif screen == "launch:cold":

        async def launch_is_still_starting(package: str, activity: str | None = None) -> None:
            return None

        monkeypatch.setattr(fake, "launch_app", launch_is_still_starting)
    else:
        fake.use_screen(screen)

    outcome = await _invoke(tools[tool_name], args)

    assert outcome.is_error, f"{tool_name} 这条用例要的是判定不成功，实际：{outcome.content[:200]}"
    assert len(outcome.images) == 1
    assert outcome.images[0].caption == "动作后的屏幕"
    assert "动作后的屏幕" in outcome.content


async def test_failed_action_does_not_attach_when_the_screen_went_dark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """动作之后熄屏了：那时的截图里没有应用界面，附了只会误导。"""
    _pillow_or_skip()
    tools, fake = _view_tools(tmp_path)
    real_tap = fake.tap

    async def tap_then_screen_off(x: int, y: int) -> None:
        await real_tap(x, y)
        fake.set_screen_state(screen="off")

    monkeypatch.setattr(fake, "tap", tap_then_screen_off)

    outcome = await _invoke(tools["mobile_tap"], TapArgs(text="相册"))

    assert outcome.is_error
    assert outcome.images == []
    assert "capture_png" not in fake.calls


async def test_attach_failure_without_pillow_is_stated_not_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没装 Pillow：文字里还写着"附图"，模型就会以为自己看过画面。必须明说没附上。"""
    tools, _ = _view_tools(tmp_path)
    # 让 `from PIL import Image` 真的失败（None 在 sys.modules 里 = 导入被中止），
    # 走的是 compress_for_model 里真实的那条分支。
    monkeypatch.setitem(sys.modules, "PIL", None)

    outcome = await _invoke(tools["mobile_observe"], ObserveArgs())

    assert outcome.images == []
    assert "附图失败" in outcome.content
    assert "Pillow" in outcome.content
    assert "设置" in outcome.content, "图附不了，控件树照常给"


async def test_attach_failure_that_cannot_write_to_disk_is_stated_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """截图写不进附件目录是 OSError，不是 MobileError：它不能把整次工具调用炸掉。"""
    tools, fake = _view_tools(tmp_path)

    async def capture_fails() -> bytes:
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(fake, "capture_png", capture_fails)

    outcome = await _invoke(tools["mobile_observe"], ObserveArgs())

    assert outcome.images == []
    assert "附图失败" in outcome.content
    assert "Permission denied" in outcome.content
    assert "设置" in outcome.content


async def test_observe_marks_wheels_as_swipe_only() -> None:
    """滚轮只显示**当前值**：想选「上午」时，树上只有「下午」。标成"可点 可滚动"，
    模型会去找「上午」、找不到就盲点——真机上把整个设置页点没了，连着循环了三轮。"""
    tools, fake = _tools()
    fake.set_screen(
        foreground=ForegroundApp(package="com.android.deskclock", activity=".SetAlarmActivity"),
        nodes=[
            UiNode(
                index=0,
                text="下午",
                resource_id="com.android.deskclock:id/amPm",
                class_name="android.widget.NumberPicker",
                clickable=True,
                scrollable=True,
                bounds=(235, 782, 610, 1324),
            ),
            UiNode(
                index=1,
                text="确定",
                resource_id="android:id/button2",
                class_name="android.widget.Button",
                clickable=True,
                bounds=(1248, 686, 1331, 769),
            ),
        ],
    )

    content = (await _invoke(tools["mobile_observe"], ObserveArgs())).content

    wheel = next(item for item in content.splitlines() if "amPm" in item)
    assert "滚轮" in wheel and "点击无效" in wheel and "mobile_set_wheel" in wheel
    assert "可点" not in wheel
    button = next(item for item in content.splitlines() if "button2" in item)
    assert "可点" in button, "普通按钮照常标可点"


async def test_list_devices_marks_the_one_being_operated() -> None:
    """多设备时最危险的错误是"以为在操作 A，实际是 B"——列表必须带标记。"""
    tools, fake = _tools()
    outcome = await _call(tools["mobile_list_devices"])

    assert outcome.is_error is False
    assert fake.serial in outcome.content
    assert "当前操作这台" in outcome.content
    assert "在线" in outcome.content
    devices = outcome.value
    assert isinstance(devices, list) and len(devices) == 1
    assert devices[0]["selected"] is True


async def test_current_app_is_a_light_probe_not_an_observe() -> None:
    """查前台不该付整棵树的代价：不许触发 observe。"""
    tools, fake = _tools()
    fake.use_screen("settings")
    outcome = await _call(tools["mobile_current_app"])

    assert outcome.is_error is False
    assert "com.android.settings" in outcome.content
    assert "mobile_observe" in outcome.content  # 明确指路：要看内容用哪个
    assert "observe" not in fake.calls
    assert "current_app" in fake.calls


async def test_current_app_handles_screen_off() -> None:
    """熄屏时 dumpsys 拿不到 mCurrentFocus——要说清是屏幕状态，不是"没有前台"。"""
    tools, fake = _tools()
    fake.set_screen(foreground=None, nodes=[], total_nodes=0)
    outcome = await _call(tools["mobile_current_app"])

    assert outcome.is_error is False
    assert "查不到前台窗口" in outcome.content
    assert "熄" in outcome.content


async def test_mobile_batch_runs_mixed_steps_in_order() -> None:
    """批次把多次模型往返压成一次，但每一步仍给出单独结论。"""
    tools, _ = _tools()
    outcome = await tools["mobile_batch"].handler(
        ToolContext(session_id="s_test", turn=0, step=0),
        BatchArgs(
            steps=[
                BatchTapStep(text="设置", intent="打开设置"),
                BatchKeyStep(key="home", intent="回桌面"),
            ]
        ),
    )

    assert outcome.is_error is False
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.SUCCEEDED
    value = outcome.value
    assert isinstance(value, dict)
    assert value["total"] == 2
    assert value["executed"] == 2
    assert value["completed"] is True
    assert [step["action"] for step in value["steps"]] == ["tap", "key"]
    assert all(step["ok"] for step in value["steps"])


async def test_mobile_batch_stops_at_first_unconfirmed_step() -> None:
    """未确认即停：后面已交给模型的步骤不能继续执行。"""
    tools, _ = _tools()
    outcome = await tools["mobile_batch"].handler(
        ToolContext(session_id="s_test", turn=0, step=0),
        BatchArgs(
            steps=[
                BatchTapStep(text="这个按钮不存在", intent="故意点错"),
                BatchKeyStep(key="home", intent="不应该执行"),
            ]
        ),
    )

    assert outcome.is_error is True
    value = outcome.value
    assert isinstance(value, dict)
    assert value["total"] == 2
    assert value["executed"] == 1
    assert value["completed"] is False
    assert "第 1 步未确认" in outcome.content
    assert "后面 1 步没有执行" in outcome.content


def test_mobile_batch_schema_caps_five_steps() -> None:
    """五步上限写进 schema，不靠 handler 自觉。"""
    with pytest.raises(ValidationError):
        BatchArgs(steps=[BatchTapStep(x=100, y=500) for _ in range(6)])
