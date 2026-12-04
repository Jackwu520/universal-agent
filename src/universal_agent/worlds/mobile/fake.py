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
    UiNode,
)
from universal_agent.worlds.mobile.verify import hit_test

_LAUNCHER_FG = ForegroundApp(package="com.fake.launcher", activity=".Home")
_SETTINGS_FG = ForegroundApp(package="com.android.settings", activity=".Settings")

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

    def use_screen(self, name: str) -> None:
        """直接切到某一屏（测试/演示用，不经过点击）。"""
        if name not in self._screens:
            raise KeyError(f"未知屏幕 {name!r}，可用：{sorted(self._screens)}")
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
