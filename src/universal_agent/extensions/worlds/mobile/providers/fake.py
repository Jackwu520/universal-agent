"""Mobile World 的内存实现：一台"纸糊的手机"。

它的价值不是演示，而是让 **capability 层与 Agent 链路可以在没有手机的情况下被验证**：
`mobile_observe` 的文本格式、截图的引用形状、`UNREACHABLE` / `TIMEOUT` 两条失败分支，
都能在这里稳定复现。真机只能证明"这台设备能跑"，证明不了"每条分支都对"。

故障注入（`set_offline` / `set_timeout`）与 `MockHomeStore.inject` 同一个理由：
设备掉线与命令超时是移动端最常见的两种失败，而"只看返回值"的实现在测试里永远遇不到它们。

**它不是真机替身。** 所有数据都是写死的样本，截图是一张纯色 PNG。
用它跑出来的结论只能写成"离线测试通过"，不能写成"真机通过"。
"""

from __future__ import annotations

import struct
import time
import zlib
from typing import Literal

from universal_agent.extensions.capabilities.contracts.types import ActionStatus, ToolDefinition
from universal_agent.extensions.worlds.mobile.resources.attachments import AttachmentStore
from universal_agent.extensions.worlds.mobile.resources.model import (
    ConnectedDevice,
    ConnectionKind,
    DeviceInfo,
    DeviceState,
    ForegroundApp,
    KeyName,
    MobileError,
    MobileSnapshot,
    ScreenshotRef,
    ScreenState,
    SwipeDelivery,
    UiNode,
    input_text_problem,
    launch_problem,
    uri_problem,
)
from universal_agent.extensions.worlds.mobile.resources.vision import VisionLocator
from universal_agent.extensions.worlds.mobile.services.caps import build_mobile_tools
from universal_agent.extensions.worlds.mobile.services.verify import hit_test

_LAUNCHER_FG = ForegroundApp(package="com.fake.launcher", activity=".Home")
_SETTINGS_FG = ForegroundApp(package="com.android.settings", activity=".Settings")

# 假设备"装了什么"。启动不在表里的包会失败——这是为了覆盖"包不存在"这条分支，
# 而不是为了让假设备显得聪明。
_KNOWN_PACKAGES = {
    "com.fake.launcher": "home",
    "com.android.settings": "settings",
}

_LAUNCHER_NODES = [
    UiNode(
        index=0,
        text="第 1 屏，共 2 屏",
        class_name="android.widget.TextView",
        bounds=(0, 60, 1080, 140),
    ),
    UiNode(
        index=1,
        text="设置",
        resource_id="com.fake.launcher:id/icon",
        class_name="android.widget.TextView",
        clickable=True,
        bounds=(60, 400, 300, 640),
    ),
    # 可点但没有配置跳转：用来覆盖"命中控件却毫无反应"这条分支（真实世界里
    # 就是那种点了没反应的死按钮）。
    UiNode(
        index=2,
        text="相册",
        resource_id="com.fake.launcher:id/icon",
        class_name="android.widget.TextView",
        clickable=True,
        bounds=(360, 400, 600, 640),
    ),
    UiNode(
        index=3,
        text="8:30",
        class_name="android.widget.TextView",
        bounds=(60, 160, 400, 260),
    ),
]

_SCROLL_CONTAINER_BOUNDS = (0, 240, 1080, 2100)
_ROW_PITCH = 200
_LIST_SCREEN = "list"
# 列表屏的前台与设置页相同：滚动不会换 App，这正是"前台不变、内容在动"的真实形状。
_SCROLL_FG = _SETTINGS_FG


def _scroll_page(start: int, *, scrollable: bool = True) -> list[UiNode]:
    """一页"长列表"：容器 + 6 行文字。

    行号从 `start` 开始、行高固定，因此相邻两页必然共享 5 行、位移恒为一行高——
    这是给位移测量准备的**可预测样本**：中位数应该正好等于 `-_ROW_PITCH`。
    容器本身不动（bounds 两次相同），它的位移是 0，正好用来验证"中位数不被个别节点带偏"。
    """
    container = UiNode(
        index=0,
        class_name="androidx.recyclerview.widget.RecyclerView",
        scrollable=scrollable,
        bounds=_SCROLL_CONTAINER_BOUNDS,
    )
    rows = [
        UiNode(
            index=index + 1,
            text=f"项目{start + index}",
            class_name="android.widget.TextView",
            bounds=(60, 300 + index * _ROW_PITCH, 1020, 300 + index * _ROW_PITCH + 180),
        )
        for index in range(6)
    ]
    return [container, *rows]


_SETTINGS_NODES = [
    UiNode(
        index=0,
        text="设置",
        resource_id="com.android.settings:id/homepage_title",
        class_name="android.widget.TextView",
        bounds=(60, 120, 400, 190),
    ),
    UiNode(
        index=1,
        text="搜索设置",
        resource_id="com.android.settings:id/search_action_bar",
        class_name="android.widget.EditText",
        clickable=True,
        bounds=(60, 210, 1020, 300),
    ),
    UiNode(
        index=2,
        text="网络和互联网",
        desc="",
        resource_id="com.android.settings:id/dashboard_tile",
        class_name="android.widget.TextView",
        clickable=True,
        bounds=(60, 340, 1020, 460),
    ),
    UiNode(
        index=3,
        text="WLAN",
        resource_id="com.android.settings:id/switch_widget",
        class_name="android.widget.Switch",
        clickable=True,
        bounds=(760, 520, 1020, 610),
    ),
    UiNode(
        index=4,
        text="WLAN-A-5G",
        class_name="android.widget.TextView",
        bounds=(60, 640, 700, 720),
    ),
    UiNode(
        index=5,
        text="电池",
        resource_id="com.android.settings:id/dashboard_tile",
        class_name="android.widget.TextView",
        clickable=True,
        bounds=(60, 780, 1020, 900),
    ),
]


class _FakeWheel:
    """一张"纸糊的滚轮"：值在一张表里循环，拖动按**确定的格数**移动。

    真滚轮的物理（惯性、吸附）随 App 与手势速度而变，假设备不模拟它——
    它要验证的是 capability 层的闭环逻辑（探一步、学刻度、修正、终判值相等），
    所以"一格多少像素"必须是测试写死的确定值，而不是又一层需要猜的物理。
    """

    def __init__(
        self,
        node: UiNode,
        values: list[str],
        index: int,
        *,
        pitch_px: int,
        wrap: bool,
        inverted: bool,
    ) -> None:
        self.node = node
        self.values = values
        self.index = index
        self.pitch_px = pitch_px
        self.wrap = wrap
        self.inverted = inverted

    def handles(self, start_x: int, start_y: int, end_x: int, end_y: int) -> bool:
        """这次滑动打在滚轮上吗：竖直方向、起点落在滚轮的横向范围与纵向邻域内。"""
        x1, y1, x2, y2 = self.node.bounds or (0, 0, 0, 0)
        vertical = abs(end_y - start_y) >= abs(end_x - start_x)
        return vertical and x1 <= start_x <= x2 and (y1 - 80) <= start_y <= (y2 + 80)

    def drag(self, start_y: int, end_y: int) -> str | None:
        """按拖动距离移动 index，返回新值；低于 touch slop 视为没动（返回 None）。"""
        dy = start_y - end_y  # >0 = 手指上滑
        if abs(dy) < 40:
            return None
        items = max(1, abs(dy) // self.pitch_px)
        step = items if (dy > 0) != self.inverted else -items
        if self.wrap:
            self.index = (self.index + step) % len(self.values)
        else:
            self.index = max(0, min(self.index + step, len(self.values) - 1))
        return self.values[self.index]


class FakeMobileStore:
    """实现 `MobileStore`，数据全在内存。"""

    def __init__(
        self,
        *,
        serial: str = "FAKE00000001",
        model: str = "Pixel 7（模拟）",
        android_version: str = "14",
        sdk: int = 34,
        width: int = 1080,
        height: int = 2400,
        attachments: AttachmentStore | None = None,
        unicode_text: bool = False,
    ) -> None:
        self.serial = serial
        # 设备端输入法能不能收非 ASCII。默认 False：对应"没装 ADB Keyboard"的手机，
        # 中文必须被明确拒绝，而不是被假设备悄悄吞掉。
        self.unicode_text = unicode_text
        self._info = DeviceInfo(
            serial=serial,
            model=model,
            android_version=android_version,
            sdk=sdk,
            width=width,
            height=height,
            # 假手机默认竖屏；横屏样本由测试自己用 model_copy 构造。
            rotation=0,
            density=420,
            connection=ConnectionKind.USB,
            state=DeviceState.DEVICE,
        )
        # 屏幕与锁屏状态：默认"亮屏、未锁屏"，也就是看得见界面。
        # 测试用 set_screen_state() 模拟熄屏 / 变暗 / 停在锁屏。
        self.screen: ScreenState = "on"
        self.keyguard: bool | None = False
        # 两屏：桌面与设置。点击/按键会在这两屏之间迁移，让"动作后界面是否变化"
        # 变成一个可测的事实，而不是需要人去点手机才能观察到的东西。
        self._screens: dict[str, tuple[ForegroundApp, list[UiNode], int]] = {
            "home": (_LAUNCHER_FG, list(_LAUNCHER_NODES), 42),
            "settings": (_SETTINGS_FG, list(_SETTINGS_NODES), 143),
        }
        self._current = "home"
        self._stack: list[str] = []
        # 哪个可点文字的点击会跳到哪一屏。"相册"故意不在表里：点了应该什么都不发生。
        self._links: dict[str, str] = {"设置": "settings"}
        # deep link 注册表：URI → (目标屏, 目标包名)。测试用 register_uri 填。
        self._uris: dict[str, tuple[str, str]] = {}
        self.foreground: ForegroundApp | None = None
        self.nodes: list[UiNode] = []
        self.total_nodes = 0
        self.truncated = False
        # 滚动页：swipe 每次前进一页，最后一页再划就不动（= 到列表边界）。
        # 三页起手，足够覆盖"滚动成功 / 到边界 / 反向"三种判定。
        self._pages: list[list[UiNode]] = [_scroll_page(n) for n in (1, 2, 3)]
        self._page = 0
        self._scroll_mode: Literal["advance", "none", "reverse"] = "advance"
        self._scrollable = True
        self._unstable = False
        # 纸糊的滚轮：install_wheel() 装上，_apply() 换屏时拆掉。
        self._wheel: _FakeWheel | None = None
        self._apply("home")
        self._offline = False
        self._timeout = False
        self._attachments = attachments
        self.calls: list[str] = []

    # —— 测试 / 演示用 ——

    def set_offline(self, value: bool = True) -> None:
        self._offline = value

    def set_timeout(self, value: bool = True) -> None:
        self._timeout = value

    def set_screen_state(self, *, screen: ScreenState, keyguard: bool | None = False) -> None:
        """让接下来的观察"看不见界面"：熄屏 / 变暗 / 息屏显示，或亮着但停在锁屏。

        只改快照里报告的状态，不动节点：真机上熄屏时 uiautomator 给的是另一棵树，
        而这里要验的是 capability 层**会不会被空树（或锁屏自己的树）带偏**，
        所以由测试自己决定这时屏幕上留什么节点。
        """
        self.screen = screen
        self.keyguard = keyguard

    def set_unstable(self, value: bool = True) -> None:
        """模拟"等到上限界面还没停"：swipe 返回 stable=False，判定必须放弃结论。"""
        self._unstable = value

    def set_scroll_behavior(self, mode: Literal["advance", "none", "reverse"]) -> None:
        self._scroll_mode = mode

    def set_scrollable(self, value: bool) -> None:
        """关掉容器的 scrollable 标记：模拟自绘列表（能滚但不上报）。"""
        self._scrollable = value
        if self._current == _LIST_SCREEN:
            self._apply_page()

    def set_scroll_pages(self, pages: list[list[UiNode]]) -> None:
        self._pages = pages
        self._page = 0
        if self._current == _LIST_SCREEN:
            self._apply_page()

    def use_page(self, index: int) -> None:
        """直接跳到某一页（测试用：覆盖"已经滚过一段再反向"这类前置状态）。"""
        if not self._pages:
            raise KeyError("当前没有滚动页")
        self._page = max(0, min(index, len(self._pages) - 1))
        self._apply_page()

    def use_screen(self, name: str) -> None:
        """直接切到某一屏（测试/演示用，不经过点击）。"""
        if name == _LIST_SCREEN:
            self._stack.clear()
            self._page = 0
            self._apply_page()
            return
        if name not in self._screens:
            raise KeyError(f"未知屏幕 {name!r}，可用：{sorted(self._screens)}｜{_LIST_SCREEN}")
        self._stack.clear()
        self._apply(name)

    def install_wheel(
        self,
        *,
        values: list[str],
        index: int = 0,
        resource_id: str = "com.fake.wheel:id/picker",
        bounds: tuple[int, int, int, int] = (600, 700, 1000, 1300),
        pitch_px: int = 150,
        wrap: bool = True,
        inverted: bool = False,
    ) -> None:
        """把当前屏换成"带一个滚轮的一屏"，之后的竖直滑动会按格拨动这个轮子。

        `values` 是滚轮的完整取值表（按显示顺序），`index` 是起始位置；
        `pitch_px` 是"拖多少像素走一格"——真机这个数随 App 而变，这里由测试写死，
        正是为了让"现场标定"这件事可以被断言。
        """
        node = UiNode(
            index=0,
            text=values[index],
            resource_id=resource_id,
            class_name="android.widget.NumberPicker",
            clickable=True,
            scrollable=True,
            bounds=bounds,
        )
        self.set_screen(
            foreground=_SETTINGS_FG, nodes=[node], total_nodes=1
        )
        self._wheel = _FakeWheel(
            node,
            list(values),
            index,
            pitch_px=pitch_px,
            wrap=wrap,
            inverted=inverted,
        )

    def set_screen(
        self,
        *,
        foreground: ForegroundApp | None,
        nodes: list[UiNode],
        total_nodes: int | None = None,
    ) -> None:
        self.foreground = foreground
        self.nodes = nodes
        self.total_nodes = total_nodes if total_nodes is not None else len(nodes)

    # —— MobileStore ——

    async def device_info(self) -> DeviceInfo:
        self.calls.append("device_info")
        self._guard()
        return self._info

    async def list_devices(self) -> list[ConnectedDevice]:
        self.calls.append("list_devices")
        self._guard()
        return [
            ConnectedDevice(
                serial=self.serial,
                state=DeviceState.DEVICE.value,
                connection=ConnectionKind.USB,
                selected=True,
            )
        ]

    async def current_app(self) -> ForegroundApp | None:
        self.calls.append("current_app")
        self._guard()
        return self.foreground

    async def observe(self) -> MobileSnapshot:
        self.calls.append("observe")
        self._guard()
        return MobileSnapshot(
            device=self._info,
            foreground=self.foreground,
            screen=self.screen,
            keyguard=self.keyguard,
            nodes=list(self.nodes),
            total_nodes=self.total_nodes,
            truncated=self.truncated,
            captured_at=time.time(),
        )

    async def tap(self, x: int, y: int) -> None:
        self.calls.append(f"tap:{x},{y}")
        self._guard()
        node = hit_test(self.nodes, x, y)
        if node is None:
            # 点空白：合法 no-op，什么都不该发生。
            return
        target = self._links.get(node.text)
        if target is not None and target != self._current:
            self._stack.append(self._current)
            self._apply(target)

    async def press_key(self, key: KeyName) -> None:
        self.calls.append(f"key:{key}")
        self._guard()
        if key == "home":
            self._stack.clear()
            self._apply("home")
        elif self._stack:
            self._apply(self._stack.pop())
        # back 且没有可返回的屏：保持不动（真实设备上就是这么表现）。

    async def home_component(self) -> str | None:
        self.calls.append("home_component")
        self._guard()
        return "com.fake.launcher/.Home"

    async def unicode_text_supported(self) -> bool:
        self.calls.append("unicode_text_supported")
        return self.unicode_text

    async def input_text(self, text: str) -> None:
        self.calls.append(f"input_text:{text}")
        self._guard()
        problem = input_text_problem(text, unicode_ok=self.unicode_text)
        if problem is not None:
            raise MobileError(ActionStatus.FAILED, problem)
        # 真机上文字进的是**当前有焦点**的输入框；假设备没有焦点概念，
        # 就用"当前屏上第一个可用的 EditText"代替。找不到就什么都不发生——
        # 这正好对应真机上"没先点输入框就打字"的结果（文字丢了）。
        for index, node in enumerate(self.nodes):
            if node.class_name.endswith("EditText") and node.enabled:
                self.nodes[index] = node.model_copy(update={"text": node.text + text})
                return

    async def clear_text(self) -> None:
        self.calls.append("clear_text")
        self._guard()
        if not self.unicode_text:
            raise MobileError(
                ActionStatus.FAILED,
                "清空输入框需要设备端输入法支持（ADB Keyboard）",
            )
        # 与 input_text 同一套"焦点"约定：当前屏上第一个可用的 EditText。
        for index, node in enumerate(self.nodes):
            if node.class_name.endswith("EditText") and node.enabled:
                self.nodes[index] = node.model_copy(update={"text": ""})
                return

    async def list_packages(self, query: str = "") -> list[str]:
        self.calls.append(f"list_packages:{query}")
        self._guard()
        packages = sorted(_KNOWN_PACKAGES)
        needle = query.strip().lower()
        if not needle:
            return packages
        return [name for name in packages if needle in name.lower()]

    async def launch_app(self, package: str, activity: str | None = None) -> None:
        self.calls.append(f"launch_app:{package}")
        self._guard()
        problem = launch_problem(package, activity)
        if problem is not None:
            raise MobileError(ActionStatus.FAILED, problem)
        screen = _KNOWN_PACKAGES.get(package)
        if screen is None:
            raise MobileError(
                ActionStatus.FAILED,
                f"设备上没有找到包 {package} 的可启动入口（monkey: No activities found）",
            )
        # 启动新 App 等于开一个新的任务栈：之前的返回栈不该继续存在。
        self._stack.clear()
        self._apply(screen)

    def register_uri(self, uri: str, *, screen: str, package: str) -> None:
        """注册一条 deep link：`open_uri(uri)` 会切到 `screen`，并报出 `package`。

        与 `_links`（点击跳转表）同一个思路：假设备不实现 Android 的 intent 解析，
        "URI 能不能被处理"由测试直接声明——要验的是 capability 层对
        「命中 / 没有处理者 / 前台没变」三种结局的判定，不是 intent 系统。
        """
        self._uris[uri] = (screen, package)

    async def open_uri(self, uri: str) -> str | None:
        self.calls.append(f"open_uri:{uri}")
        self._guard()
        problem = uri_problem(uri)
        if problem is not None:
            raise MobileError(ActionStatus.FAILED, problem)
        hit = self._uris.get(uri)
        if hit is None:
            # 真机行为：没有任何 app 能处理这个 URI 时，`am` 输出 Error 且退出码为 0。
            raise MobileError(
                ActionStatus.FAILED,
                f"系统无法打开 {uri}：设备上没有 app 注册了这个 scheme（am: Error）",
            )
        screen, package = hit
        self._stack.clear()
        self._apply(screen)
        return package

    async def swipe(
        self, start_x: int, start_y: int, end_x: int, end_y: int, duration_ms: int
    ) -> SwipeDelivery:
        """滑一页。

        它**不判断方向**：页码增减由 `_scroll_mode` 决定，跟手指往哪划无关。
        这是刻意留的缺陷——真实设备上"反向滚动"就是这么来的（用户/应用行为与
        手势方向相反），判定树必须能识别它，而不是让假设备提前把方向掰正。
        """
        self.calls.append(f"swipe:{start_x},{start_y},{end_x},{end_y},{duration_ms}")
        self._guard()
        wheel = self._wheel
        if wheel is not None and wheel.handles(start_x, start_y, end_x, end_y):
            new_text = wheel.drag(start_y, end_y)
            if new_text is not None:
                for position, node in enumerate(self.nodes):
                    if node.resource_id == wheel.node.resource_id:
                        self.nodes[position] = node.model_copy(update={"text": new_text})
                        break
            return SwipeDelivery(stable=True, waited_ms=250, samples=2)
        if self._unstable:
            return SwipeDelivery(stable=False, waited_ms=3000, samples=3)
        if self._current != _LIST_SCREEN or not self._pages:
            return SwipeDelivery(stable=True, waited_ms=20, samples=2)
        if self._scroll_mode == "advance" and self._page + 1 < len(self._pages):
            self._page += 1
            self._apply_page()
        elif self._scroll_mode == "reverse" and self._page > 0:
            self._page -= 1
            self._apply_page()
        return SwipeDelivery(stable=True, waited_ms=350, samples=2)

    async def capture_png(self) -> bytes:
        self.calls.append("capture_png")
        self._guard()
        return _solid_png(self._info.width or 1080, self._info.height or 2400)

    async def screenshot(self) -> ScreenshotRef:
        self.calls.append("screenshot")
        self._guard()
        if self._attachments is None:
            raise MobileError(
                ActionStatus.FAILED, "FakeMobileStore 未配置 AttachmentStore，无法保存截图"
            )
        return self._attachments.save_png(await self.capture_png())

    # —— 内部 ——

    def _apply(self, name: str) -> None:
        foreground, nodes, total = self._screens[name]
        self._current = name
        self.foreground = foreground
        self.nodes = list(nodes)
        self.total_nodes = total
        self.truncated = False
        self._wheel = None  # 换屏了，装在这个屏上的滚轮自然不在了

    def _apply_page(self) -> None:
        """把当前页的节点装到"屏幕"上。容器是否标记 scrollable 由开关决定。"""
        if not self._pages:
            return
        self._current = _LIST_SCREEN
        self.foreground = _SCROLL_FG
        nodes = self._pages[self._page]
        if not self._scrollable:
            nodes = [
                node.model_copy(update={"scrollable": False}) if node.scrollable else node
                for node in nodes
            ]
        self.nodes = list(nodes)
        self.total_nodes = len(nodes)
        self.truncated = False

    def _guard(self) -> None:
        if self._timeout:
            raise MobileError(
                ActionStatus.TIMEOUT, "adb shell 超过 10s 未返回，设备可能卡顿（结果未知）"
            )
        if self._offline:
            raise MobileError(
                ActionStatus.UNREACHABLE,
                f"没有找到 serial={self.serial} 的设备（当前已连接的：无）",
            )


def _solid_png(width: int, height: int) -> bytes:
    """生成一张尺寸正确、内容纯色的合法 PNG。

    只为了"截图落盘"这条链路能在离线测试里被完整验证：文件存在、尺寸对、sha256 稳定。
    真截图的像素内容不参与 M0 的任何判据。
    """
    row = b"\x00" + bytes((32, 48, 64)) * width
    raw = row * height

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


def build_fake_mobile_tools(
    attachments: AttachmentStore | None = None,
    *,
    vision: VisionLocator | None = None,
    view_by_default: bool = False,
) -> list[ToolDefinition]:
    """装配入口：一组挂在假手机上的 capability。

    与 `build_mock_home_tools` 一样只返回 tools：产品层只关心"装哪些工具"，
    需要拿到 store 注入故障的调用方自己构造。
    """
    return build_mobile_tools(
        FakeMobileStore(attachments=attachments),
        simulated=True,
        vision=vision,
        attachments=attachments,
        view_by_default=view_by_default,
    )


__all__ = ["FakeMobileStore", "build_fake_mobile_tools"]
