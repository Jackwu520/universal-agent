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

from universal_agent.tools.types import ActionStatus, ToolDefinition
from universal_agent.worlds.mobile.attachments import AttachmentStore
from universal_agent.worlds.mobile.caps import build_mobile_tools
from universal_agent.worlds.mobile.model import (
    ConnectionKind,
    DeviceInfo,
    DeviceState,
    ForegroundApp,
    KeyName,
    MobileError,
    MobileSnapshot,
    ScreenshotRef,
    SwipeDelivery,
    UiNode,
    input_text_problem,
    launch_problem,
)
from universal_agent.worlds.mobile.verify import hit_test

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
    ) -> None:
        self.serial = serial
        self._info = DeviceInfo(
            serial=serial,
            model=model,
            android_version=android_version,
            sdk=sdk,
            width=width,
            height=height,
            density=420,
            connection=ConnectionKind.USB,
            state=DeviceState.DEVICE,
        )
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

    async def observe(self) -> MobileSnapshot:
        self.calls.append("observe")
        self._guard()
        return MobileSnapshot(
            device=self._info,
            foreground=self.foreground,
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

    async def input_text(self, text: str) -> None:
        self.calls.append(f"input_text:{text}")
        self._guard()
        problem = input_text_problem(text)
        if problem is not None:
            raise MobileError(ActionStatus.FAILED, problem)
        # 真机上文字进的是**当前有焦点**的输入框；假设备没有焦点概念，
        # 就用"当前屏上第一个可用的 EditText"代替。找不到就什么都不发生——
        # 这正好对应真机上"没先点输入框就打字"的结果（文字丢了）。
        for index, node in enumerate(self.nodes):
            if node.class_name.endswith("EditText") and node.enabled:
                self.nodes[index] = node.model_copy(update={"text": node.text + text})
                return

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

    async def screenshot(self) -> ScreenshotRef:
        self.calls.append("screenshot")
        self._guard()
        if self._attachments is None:
            raise MobileError(
                ActionStatus.FAILED, "FakeMobileStore 未配置 AttachmentStore，无法保存截图"
            )
        data = _solid_png(self._info.width or 1080, self._info.height or 2400)
        return self._attachments.save_png(data)

    # —— 内部 ——

    def _apply(self, name: str) -> None:
        foreground, nodes, total = self._screens[name]
        self._current = name
        self.foreground = foreground
        self.nodes = list(nodes)
        self.total_nodes = total
        self.truncated = False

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


def build_fake_mobile_tools(attachments: AttachmentStore | None = None) -> list[ToolDefinition]:
    """装配入口：一组挂在假手机上的 capability。

    与 `build_mock_home_tools` 一样只返回 tools：产品层只关心"装哪些工具"，
    需要拿到 store 注入故障的调用方自己构造。
    """
    return build_mobile_tools(FakeMobileStore(attachments=attachments), simulated=True)


__all__ = ["FakeMobileStore", "build_fake_mobile_tools"]
