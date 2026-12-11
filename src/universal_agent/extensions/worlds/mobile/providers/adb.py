"""ADB 适配器：整个 Mobile World 里**唯一**接触 `subprocess` 的地方。

## 为什么"防任意命令"不靠过滤

一个 `shell(cmd: str)` 形状的接口，无论加多少黑名单都防不住——`;`、`&&`、反引号、
`$(...)`、`--` 参数注入，每漏一个就是一条任意命令执行。所以这里**在表达能力上就没有那个形状**：
对外只有 `device_info / observe / screenshot` 三个方法，每个方法内部写死一条 argv 数组，
`create_subprocess_exec(*argv)` 从不经过 shell。模型能影响的只有 `serial` 与超时，
而 `serial` 来自配置、不经模型。

## 为什么不让"退出码 0"等于"设备正常"

`adb` 是个很会撒谎的工具：`adb devices` 能列出设备而 `adb shell` 全部超时；
`getprop` 能返回 0 但输出为空（ROM 异常）；`screencap` 能返回 0 而 stdout 是一段错误文本。
所以每个方法的成功判据都是**内容**：设备列表里这一行必须是 `device` 状态、
型号必须非空、截图的字节必须以 PNG magic 开头（见 `attachments.py`）。

## 为什么 USB 和 Wi-Fi 共用一个适配器

差别只有一个字符串：`R5CT30XXXXX`（USB）与 `192.168.1.23:5555`（TCP）。
`adb -s <serial>` 本来就统一处理两者，分成两个类只会让上层多一个判断。
`connection` 字段只是从 serial 的形状推断出来，方便模型理解"断线该重试还是该去插线"。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import re
import time
from collections.abc import Sequence

from universal_agent.agent.kernel.exceptions.errors import ConfigError
from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.mobile.resources.attachments import AttachmentStore
from universal_agent.extensions.worlds.mobile.resources.dump import parse_ui_dump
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
    UiDump,
    input_text_problem,
    launch_problem,
    uri_problem,
)

# 设备端固定的中转文件。固定路径（而不是随机名）是为了让 argv 完全静态，
# 并发由进程内的锁保证——见 `_lock`。
_DUMP_PATH = "/data/local/tmp/ua_mobile_dump.xml"

_SIZE_RE = re.compile(r"(?P<kind>Physical|Override) size:\s*(?P<w>\d+)x(?P<h>\d+)")
_DENSITY_RE = re.compile(r"(?P<kind>Physical|Override) density:\s*(?P<dpi>\d+)")
# `dumpsys window displays` 里默认显示屏的一行摘要：
#   init=1600x2560 360dpi cur=2560x1600 app=2560x1564 rng=1600x1504-2560x2464
#   mRotation=1 mDeferredRotationPauseCount=0
# `init` 是自然朝向（与 `wm size` 同口径），`cur` 是**当前朝向**下的逻辑显示尺寸，
# 也就是 `input tap` 与 `screencap` 用的坐标系。
_DISPLAY_CUR_RE = re.compile(r"\bcur=(\d+)x(\d+)")
_DISPLAY_ROTATION_RE = re.compile(r"\bmRotation=(\d+)")
# 屏幕状态（`dumpsys power`）。三个字段会互相矛盾，判定顺序见 `_parse_screen_state`。
_WAKEFULNESS_RE = re.compile(r"\bmWakefulness=(\w+)")
_DISPLAY_POWER_RE = re.compile(r"Display Power: state=(\w+)")
_USER_ACTIVITY_RE = re.compile(r"\bmUserActivitySummary=0x([0-9a-fA-F]+)")
# 锁屏是否在显示（`dumpsys window policy`）。只认 KeyguardServiceDelegate 之后的那一个
# `showing=`：整份输出里大小写相近的字段不少（mShowingDream、mKeyguardOccluded…）。
_KEYGUARD_SHOWING_RE = re.compile(r"\bshowing=(true|false)")
# `mUserActivitySummary` 的"变暗"位（PowerManager.USER_ACTIVITY_SCREEN_DIM）。
_USER_ACTIVITY_DIM = 0x2
_FOCUS_RE = re.compile(
    r"mCurrentFocus=Window\{[^}]*?\s(?P<pkg>[A-Za-z0-9_.]+)/(?P<act>[A-Za-z0-9_.$]+)"
)
_FOCUSED_APP_RE = re.compile(
    r"mFocusedApp=.*?\s(?P<pkg>[A-Za-z0-9_.]+)/(?P<act>[A-Za-z0-9_.$]+)"
)
# 第二信息源：`dumpsys activity activities` 里"当前 resumed 的 Activity"。
# 它与 `dumpsys window` 是**另一套子系统、另一组字段**，所以才有互补价值；
# 在同一份 `dumpsys window` 输出上再写一个正则不算第二个信息源。
#
# 同一件事在 Android 10 与 11 上的字段名不同，两种都要认（都是真机输出）：
#   Android 10：  mResumedActivity: ActivityRecord{422dee38 u0 com.example/.UI.play.PlayActivity t14}
#   Android 11：    Resumed: ActivityRecord{74f29fc u0 com.miui.home/.launcher.Launcher t2}
#                 ResumedActivity: ActivityRecord{74f29fc u0 com.miui.home/.launcher.Launcher t2}
# 只认第一种时，Android 11 起这个"第二信息源"会静默失效——小米平板 5 上实测如此。
# 锚定 ActivityRecord{ 之后最后一个 `pkg/act`，中间的用户 id、hash 一律用非贪婪跳过。
_RESUMED_RE = re.compile(
    r"(?:mResumedActivity|\bResumedActivity|\bResumed):\s*ActivityRecord\{[^}]*?\s"
    r"(?P<pkg>[A-Za-z0-9_.]+)/(?P<act>[A-Za-z0-9_.$]+)"
)

_DEVICE_INFO_TTL_S = 60.0
# uiautomator dump 的瞬时失败重试：最多 3 次、间隔 0.6 秒（理由见 `_dump_xml`）。
_DUMP_ATTEMPTS = 3
_DUMP_RETRY_S = 0.6
# 系统按键 → keycode。**没有接受任意 keycode 的参数**：那等于把"输入什么"交给模型。
_KEYCODES = {
    "back": "4",
    "home": "3",
    # enter 66 = KEYCODE_ENTER。多数输入法的"搜索/发送"按钮就是它：
    # 输完文字按一下，联想词列表才会变成搜索结果或把消息发出去。
    "enter": "66",
    "delete": "67",  # KEYCODE_DEL，退格
    "tab": "61",
    "space": "62",
    "volume_up": "24",
    "volume_down": "25",
    "power": "26",
}
# 唯一被认作"能打非 ASCII"的输入法：ADB Keyboard，一个靠广播提交文字的空壳 IME。
# 认组件名而不是包名——同一个包可能被装成别的组件，判错了就会把中文发进一个收不到的广播。
_ADB_KEYBOARD_IME = "com.android.adbkeyboard/.AdbIME"
# 启动 App 之后最多等多久前台切过去。冷启动（尤其首次启动）在低端机上能到 3~4 秒，
# 5 秒留一点余量；等满还没切过去就返回，由验证层如实说"无法确认"，
# 而不是在这里编一个"启动成功"。
_LAUNCH_WAIT_S = 5.0
_LAUNCH_POLL_S = 0.3
# `am start` 找不到 activity 时**退出码仍是 0**，错误只打在 stdout。
# 这条正则就是为了不让"退出码 0"被当成"起来了"。
_LAUNCH_ERROR_RE = re.compile(
    r"Error type \d|does not exist|Permission Denial|SecurityException"
)
# `am start` 成功时 stdout 里的目标组件（`Starting: Intent { ... cmp=com.xx/.Act }`）。
# 某些 ROM 不打印 cmp，此时 deep link 的判定退化为"前台有没有变"。
_OPEN_CMP_RE = re.compile(r"cmp=([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)")
# 动作后的等待：先给动画一点起步时间，再连续两次看到同一前台才认为稳定。
# 固定 sleep 在这台机器上要么太短（截图抓在动画中间）要么太长（白等 2 秒）。
_SETTLE_MIN_S = 0.35
_SETTLE_STEP_S = 0.35
_SETTLE_MAX_S = 2.5
# 滑动之后的等待是**另一套**：上面那套看的是前台，而滚动列表时前台一次都不会变，
# 它会立刻返回、把 after 抓在 fling 中途。这里改成"连续两次 dump 内容一致"才算静止。
_SCROLL_SETTLE_STEP_S = 0.25
_SCROLL_SETTLE_MAX_S = 3.0
# `authorizing` / `offline` 等会自己变好的状态，重试几次再下结论。
# 真机上撞到过：adb server 刚起时第一次 `devices` 报 authorizing，一秒后就是 device。
_PROBE_ATTEMPTS = 3
_TRANSIENT_STATES = frozenset({"authorizing", "offline", "connecting", "recovery"})


logger = logging.getLogger(__name__)

# argv 里单个参数的保留长度。`input text` 的文本、坐标、路径都可能很长，
# 但日志要能一行读完；更长的部分对定位问题没有增量价值。
_ARG_CLIP = 60


def _clip_arg(value: object) -> str:
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= _ARG_CLIP else text[: _ARG_CLIP - 1] + "…"


def _trace_call(
    argv: list[str],
    *,
    returncode: int | None,
    out: bytes,
    err: bytes,
    started: float,
) -> None:
    """adb 调用的原始痕迹：argv、返回码、耗时、输出长度与 stderr 摘要。

    **绝不记录 stdout 内容**：`screencap` 的 stdout 是整张 PNG，
    `uiautomator dump` 是几十 KB XML，两者都会把日志撑爆且没有检索价值。
    只记字节数，需要内容时按长度去对应工具的结构化输出。
    """
    logger.debug(
        "adb run",
        extra={
            "extra_fields": {
                "kind": "adb_call",
                "argv": [_clip_arg(a) for a in argv],
                "returncode": returncode,
                "stdout_bytes": len(out),
                "stderr_tail": err.decode("utf-8", errors="replace")[-200:],
                "duration_ms": int((time.perf_counter() - started) * 1000),
            }
        },
    )


class AdbMobileStore:
    """一台通过 adb 连接的 Android 设备。

    `serial` 可以是具体设备号，也可以是 `auto`。
    **`auto` 只在恰好一台可用设备时选中它，多台时拒绝**。
    多设备场景下"自动选第一台"正是点错设备的原因：`adb` 会给
    `more than one device` 的错，而"聪明"的适配器会自己挑一台继续，
    于是操作打到了别人的手机上。宁可报错让人明确指定。
    """

    def __init__(
        self,
        serial: str,
        *,
        adb_path: str | Sequence[str] = "adb",
        timeout_s: float = 10.0,
        attachments: AttachmentStore,
        dump_max_nodes: int = 60,
        dump_max_text: int = 120,
    ) -> None:
        serial = (serial or "").strip()
        if not serial:
            raise ConfigError(
                "mobile world 需要配置设备序列号：UA_MOBILE_SERIAL"
                "（如 R5CT30XXXXX、192.168.1.23:5555，或 auto）。"
                "auto 只在恰好一台可用设备时自动选中；多台时仍要求明确指定，"
                "避免操作打到错误的手机上。"
            )
        # `auto` 不是设备 serial，是一条解析指令：首次 probe 时从 adb devices
        # 里挑唯一一台状态为 device 的设备，之后固定下来。
        # 多台时拒绝而不是"聪明地选第一台"——这正是原设计要防的点。
        self._auto = serial == "auto"
        self._auto_resolved = not self._auto
        self._auto_lock = asyncio.Lock()
        self.serial = serial
        # 允许传 argv 前缀（测试用假 adb 需要 `[python, script.py]`）。
        # 生产配置只传一个路径字符串；两条路都走"真实进程 + argv 数组"，不 mock subprocess。
        self._adb: list[str] = [adb_path] if isinstance(adb_path, str) else list(adb_path)
        if not self._adb:
            raise ConfigError("UA_MOBILE_ADB_PATH 为空")
        self._timeout = timeout_s
        # uiautomator dump 本身就要几秒（它会等界面 idle），用控制命令的超时去卡它会误报。
        self._dump_timeout = max(timeout_s, 20.0)
        self._attachments = attachments
        self._dump_max_nodes = dump_max_nodes
        self._dump_max_text = dump_max_text
        self._lock = asyncio.Lock()
        self._cache: tuple[float, DeviceInfo] | None = None
        # 桌面组件只解析一次：它在一个会话里不会变，而每条 tap 都解析一次纯属浪费。
        self._home: str | None = None

    # —— MobileStore ——

    async def device_info(self, *, refresh: bool = False) -> DeviceInfo:
        if not refresh and self._cache is not None:
            cached_at, cached = self._cache
            if time.time() - cached_at < _DEVICE_INFO_TTL_S:
                return cached

        state = await self._probe()
        model, version, sdk_raw, size_raw, density_raw, (current, rotation) = (
            await asyncio.gather(
                self._text(["shell", "getprop", "ro.product.model"]),
                self._text(["shell", "getprop", "ro.build.version.release"]),
                self._text(["shell", "getprop", "ro.build.version.sdk"]),
                self._text(["shell", "wm", "size"]),
                self._text(["shell", "wm", "density"]),
                self._display_geometry(),
            )
        )

        # 退出码 0 但型号为空，说明连上的东西不像是正常设备（或 ROM 异常）。
        # 这种情况报 FAILED 而不是返回一个"型号未知"的假成功。
        if not model:
            raise MobileError(
                ActionStatus.FAILED,
                "adb 返回了空的产品型号（getprop 输出为空），设备可能处于异常状态，命令结果不可信",
            )

        # `wm size` 报的是面板的自然（竖屏）尺寸，横屏时它和点击坐标系正好宽高互换。
        # 所以这里报出去的 width/height 必须是**当前朝向**的，与 observe 同一个口径。
        panel = _parse_size(size_raw)
        width, height = current if current is not None else _oriented(panel, rotation)
        info = DeviceInfo(
            serial=self.serial,
            model=model,
            android_version=version or None,
            sdk=_int_or_none(sdk_raw),
            width=width,
            height=height,
            panel_width=panel[0],
            panel_height=panel[1],
            rotation=rotation,
            density=_parse_density(density_raw),
            connection=ConnectionKind.TCP if ":" in self.serial else ConnectionKind.USB,
            state=state,
        )
        self._cache = (time.time(), info)
        return info

    async def list_devices(self) -> list[ConnectedDevice]:
        """列出 `adb devices` 里的**全部**设备，并标出当前操作的是哪台。

        与 `device_info` 的分工：`device_info` 回答"我手上这台是什么型号"，
        `list_devices` 回答"这台机器上还连着谁"。多设备时后者是必要的上下文——
        否则模型无法解释"为什么刚才的操作没出现在我看的屏幕上"。
        """
        raw = await self._run(
            ["devices", "-l"], limit_s=self._timeout, _skip_resolve=True
        )
        rows = _parse_devices(raw)
        # auto 还没解析时不触发解析：列设备本来就该只读，不该因为顺带看一眼
        # 就选定了设备（选择时机应留给真正要操作的那一刻）。
        current = self.serial
        devices: list[ConnectedDevice] = []
        for serial, state in sorted(rows.items()):
            devices.append(
                ConnectedDevice(
                    serial=serial,
                    state=state,
                    connection=(
                        ConnectionKind.TCP if ":" in serial else ConnectionKind.USB
                    ),
                    selected=serial == current,
                )
            )
        return devices

    async def current_app(self) -> ForegroundApp | None:
        """轻量查前台，不 dump 控件树。

        `observe` 要花 1-2 秒 dump 整棵树，而这个只需要一条 `dumpsys`——
        用来回答"现在在哪个 App"时不该付整棵树的代价。
        """
        await self._resolve_auto()
        await self._probe()
        return await self._foreground()

    async def observe(self) -> MobileSnapshot:
        info = await self.device_info()
        async with self._lock:
            xml = await self._dump_xml()
            foreground = await self._foreground()

        dump: UiDump = parse_ui_dump(
            xml, max_nodes=self._dump_max_nodes, max_text=self._dump_max_text
        )
        # 坐标空间是**当前朝向下的屏幕**，不是 `wm size` 的自然（竖屏）尺寸。
        # 实测小米平板 5 横屏：`wm size` 报 1600x2560，而 `screencap` 与 `input tap`
        # 都是 2560x1600——拿 `wm size` 当边界会把右侧 37% 的点击判成越界。
        #
        # 旋转角取**这一次 dump** 自带的，而不是 device_info 缓存里的：缓存最多过期 60 秒，
        # 中间用户把平板转个方向，缓存的宽高就反了。dump 根节点没有旋转角时才退回缓存。
        # dump 根节点的 bounds 只能当最后的兜底：它是**应用窗口**，可能比屏幕小一圈
        # （华为 SEA-AL10 竖屏实测 dump 报 1080x2239，而 `screencap` 与 `wm size` 都是
        # 1080x2340，差的是底部 101px 导航栏）。拿它当屏幕会让视觉定位的 y 系统性偏小
        # ——屏幕最下方那排图标能偏出 100px，正好点不中。
        rotation = dump.rotation if dump.rotation is not None else info.rotation
        width, height = _oriented((info.panel_width, info.panel_height), rotation)
        if width is None or height is None:
            width, height = dump.width, dump.height
        device = info.model_copy(update={"width": width, "height": height, "rotation": rotation})
        screen, keyguard = await self._screen_state()

        return MobileSnapshot(
            device=device,
            foreground=foreground,
            screen=screen,
            keyguard=keyguard,
            nodes=dump.nodes,
            total_nodes=dump.total_nodes,
            truncated=dump.truncated,
            captured_at=time.time(),
        )

    async def capture_png(self) -> bytes:
        """抓一张屏，返回**原始字节**（不落盘）。

        与 `screenshot()` 分开是因为视觉定位器要的是字节本身：先落盘再读回来，
        只是为了拿一份内存里已有的数据多绕一圈，还要多解一次"相对路径相对谁"。
        """
        # 先确认设备在，再抓屏：设备掉线时 screencap 会卡到超时，
        # 报 TIMEOUT（"结果未知"）远不如报 UNREACHABLE（"去插线"）有用。
        await self._probe()
        async with self._lock:
            return await self._run(
                ["exec-out", "screencap", "-p"],
                limit_s=self._dump_timeout,
            )

    async def screenshot(self) -> ScreenshotRef:
        return self._attachments.save_png(await self.capture_png())

    async def tap(self, x: int, y: int) -> None:
        """点一下 (x, y)。

        参数是 int，格式化进**固定长度**的 argv；不存在把字符串拼进命令的路径。
        返回前会让界面稳定下来，这样调用方紧接着抓的快照不会抓在动画中间。
        """
        await self._probe()
        await self._run(["shell", "input", "tap", str(int(x)), str(int(y))])
        await self._settle()

    async def press_key(self, key: KeyName) -> None:
        """按系统键。键名是闭集，认不出来的在类型层就被拒绝。"""
        code = _KEYCODES.get(key)
        if code is None:
            raise MobileError(
                ActionStatus.FAILED,
                f"不支持的系统按键 {key!r}；支持的是 {', '.join(sorted(_KEYCODES))}",
            )
        await self._probe()
        await self._run(["shell", "input", "keyevent", code])
        await self._settle()

    async def unicode_text_supported(self) -> bool:
        """设备端当前输入法能不能收非 ASCII。

        ADB Keyboard（`com.android.adbkeyboard/.AdbIME`）是个空壳输入法，靠广播把文字
        提交给当前焦点控件，所以中文、emoji 都能打。装没装、是不是当前默认输入法，
        都要**问设备**，不能靠配置猜——用户随时可能换回自己的输入法。
        """
        current = (
            await self._text(["shell", "settings", "get", "secure", "default_input_method"])
        ).strip()
        return current == _ADB_KEYBOARD_IME

    async def input_text(self, text: str) -> None:
        """往**当前焦点控件**输入一段文本。

        两条路：当前输入法是 ADB Keyboard 时走广播（`ADB_INPUT_B64`，UTF-8 解码，
        中文与任意 Unicode 都能打）；否则走 `input text`，只支持 ASCII。

        装不装输入法、设不设为默认**由用户决定**，这里只负责"设备支持就用车道"。

        ASCII 那条路上，第 2 段是这一层唯一被允许的"转换"：空格 → `%s`。这是 Android
        `input text` 自己的约定，设备端会把它还原成空格，所以不算改字。除此之外**一个
        字符都不改**。

        字符域由 `model.input_text_problem` 判定，不合规直接抛，**一个字节都不发**
        ——在设备上输入一半再报错，比什么都不输入更难收拾。
        """
        unicode_ok = await self.unicode_text_supported()
        problem = input_text_problem(text, unicode_ok=unicode_ok)
        if problem is not None:
            raise MobileError(ActionStatus.FAILED, problem)
        await self._probe()
        if unicode_ok:
            payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
            await self._run(
                ["shell", "am", "broadcast", "-a", "ADB_INPUT_B64", "--es", "msg", payload]
            )
        else:
            await self._run(["shell", "input", "text", text.replace(" ", "%s")])
        await self._settle()

    async def clear_text(self) -> None:
        """清空**当前焦点控件**里的文字。

        走 ADB Keyboard 的 `ADB_CLEAR_TEXT` 广播：它拿输入连接删掉光标前后的全部文字。
        没有这个输入法就没有可靠的办法（`input keyevent` 得先知道要按多少下删除），
        所以直接报错，**不假装清空**。

        广播在"没有输入连接"时是静默无效的——那正是 capability 层要在动作前后各抓一次屏
        来判定的原因，这里只负责把命令送到。
        """
        if not await self.unicode_text_supported():
            raise MobileError(
                ActionStatus.FAILED,
                "清空输入框需要设备端输入法支持（ADB Keyboard）。"
                f"当前默认输入法不是 {_ADB_KEYBOARD_IME}，无法可靠清空",
            )
        await self._probe()
        await self._run(["shell", "am", "broadcast", "-a", "ADB_CLEAR_TEXT"])
        await self._settle()

    async def list_packages(self, query: str = "") -> list[str]:
        """设备上已安装的包名（升序、去重），可按子串过滤。

        `query` 只在**本机**做字符串过滤，不进 argv：包名列表是从设备读回来的数据，
        拿用户给的词去拼命令等于把注入面从"参数"扩大到"参数 + 设备输出"。
        """
        out = await self._text(["shell", "cmd", "package", "list", "packages"])
        packages = sorted(
            {
                line.split(":", 1)[1].strip()
                for line in out.splitlines()
                if line.startswith("package:") and ":" in line
            }
        )
        needle = query.strip().lower()
        if not needle:
            return packages
        return [name for name in packages if needle in name.lower()]

    async def swipe(
        self,
        start_x: int,
        start_y: int,
        end_x: int,
        end_y: int,
        duration_ms: int,
    ) -> SwipeDelivery:
        """从 (start_x, start_y) 划到 (end_x, end_y)，然后**等内容停住**。

        参数只是四个 int 加一个 int，全部格式化进固定长度 argv；不存在拼接命令的路径。
        `int()` 是第二道保险：即便调用方传了 `300.0`，也不会出现 `"300.0"` 这种
        adb 解析不了的字符串（这是一个只有到真机才暴露的坑）。

        返回 `SwipeDelivery` 而不是 `None`：手势结束后内容可能还在惯性滚动，
        "有没有等到静止"是调用方判断"这份快照能不能当最终状态"的唯一依据。
        它仍然**不判断成败**——那是 capability 层的事。
        """
        await self._probe()
        await self._run(
            [
                "shell",
                "input",
                "swipe",
                str(int(start_x)),
                str(int(start_y)),
                str(int(end_x)),
                str(int(end_y)),
                str(int(duration_ms)),
            ]
        )
        return await self._settle_content()

    async def home_component(self) -> str | None:
        """本机的桌面组件（`pkg/.Activity`）。

        用 `resolve-activity` 问系统，**不硬编码** launcher 包名：华为是
        `com.huawei.android.launcher`，小米是 `com.miui.home`，硬编码必然换机即废。
        拿不到就返回 None——由验证层如实报"无法确认"，而不是猜一个。
        """
        if self._home is not None:
            return self._home
        try:
            raw = await self._run(
                [
                    "shell",
                    "cmd",
                    "package",
                    "resolve-activity",
                    "--brief",
                    "-a",
                    "android.intent.action.MAIN",
                    "-c",
                    "android.intent.category.HOME",
                ],
                limit_s=self._timeout,
            )
        except MobileError:
            return None
        self._home = _parse_component(raw.decode("utf-8", errors="replace"))
        return self._home

    async def launch_app(self, package: str, activity: str | None = None) -> None:
        """启动一个 App，并**等到前台真的切过去**（或等满上限）。

        两条路径，都是"先问系统"：

        1. `cmd package resolve-activity --brief` 拿到该包的 launcher activity，
           再 `am start -n pkg/act`；
        2. 问不到才退 `monkey -p pkg -c ... 1`。

        为什么不直接 `monkey`：`monkey` 在包不存在时输出
        `No activities found to run`，**退出码却可能是 0**；而 `resolve-activity`
        在包不存在时返回空行，语义清楚得多。

        **不看退出码，看输出内容**：`am start` 在 activity 不存在时同样返回 0，
        只在 stdout 打 `Error type 3` / `does not exist`。这与本模块开头
        "adb 很会撒谎"是同一条原则，也是"不能只凭退出码报告应用已打开"的落点。

        参数已经过 `launch_problem` 校验，全部是"字母/数字/下划线/点/`$`"，
        拼接后不可能含 shell 元字符。
        """
        problem = launch_problem(package, activity)
        if problem is not None:
            raise MobileError(ActionStatus.FAILED, problem)

        await self._probe()
        component = (
            f"{package}/{activity}" if activity else await self._resolve_launcher(package)
        )
        if component is not None:
            raw = await self._run(
                [
                    "shell",
                    "am",
                    "start",
                    "-a",
                    "android.intent.action.MAIN",
                    "-c",
                    "android.intent.category.LAUNCHER",
                    "-n",
                    component,
                ]
            )
            text = raw.decode("utf-8", errors="replace")
            if _LAUNCH_ERROR_RE.search(text):
                raise MobileError(
                    ActionStatus.FAILED,
                    f"启动 {component} 被系统拒绝：{_tail(text)}。"
                    "包存在但该 activity 不可由外部启动",
                )
        else:
            raw = await self._run(
                [
                    "shell",
                    "monkey",
                    "-p",
                    package,
                    "-c",
                    "android.intent.category.LAUNCHER",
                    "1",
                ]
            )
            text = raw.decode("utf-8", errors="replace")
            # 这一句是 `monkey` 表达"没这个包/没有可启动入口"的方式，退出码不可靠。
            if "No activities found" in text:
                raise MobileError(
                    ActionStatus.FAILED,
                    f"设备上没有找到包 {package} 的可启动入口（monkey: No activities found）。"
                    "请确认包名正确、应用已安装；包名不是应用名，可用 mobile_observe 的"
                    "前台字段确认",
                )

        await self._wait_foreground(package)

    async def open_uri(self, uri: str) -> str | None:
        """用 deep link 直达页面：`am start -a VIEW -d <uri>`，返回解析出的目标包名。

        与 `launch_app` 同一条纪律：**不看退出码，看输出内容**——URI 没有任何
        app 能处理时 `am` 退出码照样是 0，错误只在 stdout（`Error` / `Unable to find`）。
        成功时输出里带 `cmp=包名/Activity`，解析出来供 capability 层做前台判定；
        解析不到（某些 ROM 不打印）返回 None，判定退化为"前台有没有变"。
        """
        problem = uri_problem(uri)
        if problem is not None:
            raise MobileError(ActionStatus.FAILED, problem)

        await self._probe()
        raw = await self._run(
            [
                "shell",
                "am",
                "start",
                "-a",
                "android.intent.action.VIEW",
                "-d",
                uri,
            ]
        )
        text = raw.decode("utf-8", errors="replace")
        if _LAUNCH_ERROR_RE.search(text) or "Unable to find" in text or "Error:" in text:
            raise MobileError(
                ActionStatus.FAILED,
                f"系统无法打开 {uri}：{_tail(text)}。"
                "常见原因：设备上没有 app 注册了这个 scheme（URI 是写错还是过期？），"
                "或目标 app 没有处理外部调用的权限。可以改用 mobile_launch_app 先打开应用",
            )
        matched = _OPEN_CMP_RE.search(text)
        return matched.group(1) if matched is not None else None

    async def _resolve_launcher(self, package: str) -> str | None:
        """问系统这个包的 launcher 组件；问不到（或答案不是这个包）返回 None。"""
        try:
            raw = await self._run(
                [
                    "shell",
                    "cmd",
                    "package",
                    "resolve-activity",
                    "--brief",
                    "-a",
                    "android.intent.action.MAIN",
                    "-c",
                    "android.intent.category.LAUNCHER",
                    package,
                ],
                limit_s=self._timeout,
            )
        except MobileError:
            return None
        component = _parse_component(raw.decode("utf-8", errors="replace"))
        if component is None:
            return None
        # 系统可能给出**别的**包（比如把 intent 兜底到桌面），那不是我们要启动的东西。
        if component.split("/", 1)[0] != package:
            return None
        return component

    async def _wait_foreground(self, package: str) -> None:
        """等前台包名变成 `package`；等满就返回，**不抛**。

        为什么不复用 `_settle()`：那套判据是"连续两次前台相同"。冷启动期间前台
        一直还是**旧**的那个，两次相同会立刻认为"稳了"，随后抓的快照落在启动画面上，
        验证层就会把一次成功的启动报成"无法确认"。
        """
        deadline = time.monotonic() + _LAUNCH_WAIT_S
        while time.monotonic() < deadline:
            current = await self._focused_safely()
            if current is not None and current.split("/", 1)[0] == package:
                return
            await asyncio.sleep(_LAUNCH_POLL_S)

    # —— 内部：adb 调用 ——

    async def _settle(self) -> None:
        """等界面稳定：连续两次看到同一个前台就算稳了。

        为什么不固定 sleep：这台机器上"点设置"的转场约 400ms，慢一点的 App 能到 1.5s。
        固定 500ms 会在慢转场上抓到中间态，固定 2s 又让每次点击白等 1.5s。
        """
        await asyncio.sleep(_SETTLE_MIN_S)
        previous = await self._focused_safely()
        deadline = time.monotonic() + _SETTLE_MAX_S
        while time.monotonic() < deadline:
            await asyncio.sleep(_SETTLE_STEP_S)
            current = await self._focused_safely()
            if current == previous:
                return
            previous = current
        # 到点也返回：命令已经送达，界面还没稳不代表操作失败——
        # 后面的快照对比会给出真实结论。

    async def _focused_safely(self) -> str | None:
        """settle 期间读前台失败不算错：动作已经执行了，不该因为它反手报一个错。"""
        try:
            app = await self._foreground()
        except MobileError:
            return None
        return app.component if app is not None else None

    async def _settle_content(self) -> SwipeDelivery:
        """等**内容**停住：连续两次 dump 完全一致才算静止。

        为什么不能复用 `_settle()`：那套的判据是"前台连续两次相同"，而滚动列表时
        前台一次都不会变，它会在 0.7s 后直接返回——`input swipe` 的惯性可以再滚 1~2s，
        于是 `after` 抓在半路，位移量测出来是半截，紧接的下一次 observe 又变了个样。

        为什么比的是原始 XML 而不是解析后的节点：滚动一定会改变 `bounds`，
        XML 里必然体现；而解析 60 个节点纯属浪费（dump 本身就要 1~2s）。

        **超时不等于静止**：到点还不一致就返回 `stable=False`，让上层放弃结论。
        连续两次 dump 失败也按未静止处理（设备可能正在掉线）——这时报错没有意义，
        紧接着的 `observe()` 会把真实的错误抛出来。
        """
        started = time.monotonic()
        deadline = started + _SCROLL_SETTLE_MAX_S
        previous: str | None = None
        samples = 0
        misses = 0
        while True:
            xml = await self._dump_xml_safely()
            if xml is None:
                misses += 1
                if misses >= 2:
                    break
            else:
                misses = 0
                samples += 1
                if previous is not None and xml == previous:
                    return SwipeDelivery(
                        stable=True,
                        waited_ms=int((time.monotonic() - started) * 1000),
                        samples=samples,
                    )
                previous = xml
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(_SCROLL_SETTLE_STEP_S)
        return SwipeDelivery(
            stable=False,
            waited_ms=int((time.monotonic() - started) * 1000),
            samples=samples,
        )

    async def _dump_xml_safely(self) -> str | None:
        """settle 期间 dump 失败可以接受：界面在动时 uiautomator 本来就可能拿不到根节点。"""
        try:
            async with self._lock:
                return await self._dump_xml()
        except MobileError:
            return None

    async def _resolve_auto(self) -> None:
        """把 `serial="auto"` 解析成实际设备。**只解析一次**，之后固定。

    放在这里而不是 `__init__`：设备发现必须走真实的 adb 进程，是异步的；
    而且不能拖慢启动（runtime 装配时不探设备是有意的）。
    并发安全：多个工具同时首次调用时，只有一个解析，其余等待后直接用结果。
    """
        if not self._auto:
            return
        async with self._auto_lock:
            if self._auto_resolved:
                return
            # `devices` 子命令会忽略 -s，所以这里即便拼着 `-s auto` 也能列出全部设备。
            # 必须走 _skip_resolve，否则会递归回自己。
            raw = await self._run(
                ["devices", "-l"], limit_s=self._timeout, _skip_resolve=True
            )
            rows = _parse_devices(raw)
            ready = sorted(
                serial for serial, state in rows.items()
                if state == DeviceState.DEVICE.value
            )
            if not ready:
                known = "、".join(
                    f"{serial}({state})" for serial, state in sorted(rows.items())
                ) or "无"
                raise MobileError(
                    ActionStatus.UNREACHABLE,
                    f"auto 模式没有找到可用的 Android 设备（当前 adb devices：{known}）。"
                    "请连接设备，并确认开发者选项里的 USB 调试已开启",
                )
            if len(ready) > 1:
                raise MobileError(
                    ActionStatus.FAILED,
                    f"auto 模式检测到多台可用设备（{'、'.join(ready)}），"
                    "无法替你挑一台；请设置 UA_MOBILE_SERIAL 明确指定",
                )
            self.serial = ready[0]
            self._auto_resolved = True
            logger.info(
                "mobile serial auto-resolved",
                extra={
                    "extra_fields": {
                        "kind": "serial_resolved",
                        "serial": self.serial,
                        "candidates": len(ready),
                    }
                },
            )

    async def _probe(self) -> DeviceState:
        """确认这一台设备**就在列表里且状态是 device**。

        只认 `-s <serial>` 命中的那一行。列表里没有它（或它是 offline/unauthorized）
        就是 `UNREACHABLE`——"设备不可达"与"命令写错了"的下一步完全不同。

        **为什么要在几种状态下重试**：这不是理论上的防御，是真机上撞到的。
        adb server 每次重启（或手机刚插上）后，第一次 `devices` 会短暂返回
        `authorizing`——密钥交换还没完成。此时立刻报"用户没授权"是错的：
        用户可能一秒前刚点过允许。所以对这几个**会自己变好**的状态重试几次，
        仍然不行才如实报错。
        """
        await self._resolve_auto()
        rows = await self._device_rows()
        row = rows.get(self.serial)
        for _ in range(_PROBE_ATTEMPTS - 1):
            if row == DeviceState.DEVICE.value:
                return DeviceState.DEVICE
            # `unauthorized` 不在这个集合里：它不会自己变好，必须人去点弹窗，
            # 重试只是白白多等两秒。
            if row is not None and row not in _TRANSIENT_STATES:
                break
            await asyncio.sleep(0.4)
            rows = await self._device_rows()
            row = rows.get(self.serial)

        if row is None:
            known = "、".join(sorted(rows)) or "无"
            raise MobileError(
                ActionStatus.UNREACHABLE,
                f"没有找到 serial={self.serial} 的设备（当前已连接的：{known}）。"
                "请确认数据线/无线调试与开发者选项里的 USB 调试已开启",
            )
        if row != DeviceState.DEVICE.value:
            hint = {
                DeviceState.UNAUTHORIZED.value: "手机屏幕上有一个「允许 USB 调试吗」的弹窗，需要点允许",
                DeviceState.OFFLINE.value: "设备处于 offline：常见于线松了、刚重启完、或无线调试断线",
                "authorizing": "密钥交换还没完成（刚插上或刚点允许），稍等再试",
            }.get(row, "设备当前不可用")
            raise MobileError(
                ActionStatus.UNREACHABLE, f"设备 {self.serial} 状态为 {row}：{hint}"
            )
        return DeviceState.DEVICE

    async def _device_rows(self) -> dict[str, str]:
        raw = await self._run(["devices", "-l"], limit_s=self._timeout)
        return _parse_devices(raw)

    async def _text(self, args: list[str]) -> str:
        raw = await self._run(args, limit_s=self._timeout)
        return raw.decode("utf-8", errors="replace").strip()

    async def _dump_xml(self) -> str:
        """导出一次界面。**瞬时失败要重试**——这不是防御性编程，是真机上撞到的：

        在小米笔记的 WebView 编辑器里，同一屏连着两次 `uiautomator dump` 以退出码 1
        失败（stderr 只有一条与主题资源有关的堆栈噪声），几分钟后同样的屏连续成功。
        不重试的后果实测到了：中文已经输进输入框，而紧接着的 `after` 观察撞上这个失败，
        整次调用被报成"输入失败"——模型会重发，于是重复输入。

        只重试**瞬时**失败：超时（命令已经等满 20 秒）、设备不可达（要去插线/重连）
        都不重试，重试它们只是让错误更晚出现。
        """
        for attempt in range(1, _DUMP_ATTEMPTS + 1):
            try:
                await self._run(
                    ["shell", "uiautomator", "dump", _DUMP_PATH], limit_s=self._dump_timeout
                )
                break
            except MobileError as exc:
                if exc.status is not ActionStatus.FAILED or attempt == _DUMP_ATTEMPTS:
                    if attempt > 1 and exc.status is ActionStatus.FAILED:
                        raise MobileError(
                            ActionStatus.FAILED,
                            f"uiautomator 连续 {attempt} 次没能导出界面。"
                            "常见于界面持续动画、视频或 WebView 正在加载（小米机型上实测偶发）；"
                            "隔一两秒再 mobile_observe，不要据此判断界面上有什么，也不要连着重发动作",
                        ) from exc
                    raise
                await asyncio.sleep(_DUMP_RETRY_S)
        # 用 `exec-out cat` 而不是 `shell cat`：后者会把 CRLF 塞进输出，
        # 并且对非 ASCII 文本按设备端编码转换，XML 里的中文会变成乱码。
        raw = await self._run(["exec-out", "cat", _DUMP_PATH], limit_s=self._timeout)
        return raw.decode("utf-8", errors="replace").lstrip("\ufeff")

    async def _foreground(self) -> ForegroundApp | None:
        """当前前台组件：两个**互不相干**的信息源，第一个拿不到才问第二个。

        以前两个正则都跑在同一份 `dumpsys window` 输出上——那不是"两个保险"，
        是同一个信息源查了两遍。定制较深的 ROM 不打印 `mCurrentFocus` 时，
        两个正则一起失效，而我们只能得到一个"前台未知"。

        第二个源换成 `dumpsys activity activities` 的 `mResumedActivity`：
        另一个子系统、另一组字段，才有互补价值。

        **两者都拿不到仍然返回 None，不猜。** 编一个包名会让模型指着不存在的
        App 推理，比"未知"坏得多；锁屏、系统对话框、部分 ROM 的输出都属于这种情况。
        """
        app = await self._foreground_from_window()
        if app is not None:
            return app
        return await self._foreground_from_activity()

    async def _foreground_from_window(self) -> ForegroundApp | None:
        try:
            raw = await self._run(
                ["shell", "dumpsys", "window"], limit_s=self._dump_timeout
            )
        except MobileError:
            # 这一源读不到不代表设备不可用（observe() 之前已经 probe 过）。
            # 静默退到第二源，比让整次观察失败有用。
            return None
        text = raw.decode("utf-8", errors="replace")
        for pattern in (_FOCUS_RE, _FOCUSED_APP_RE):
            match = pattern.search(text)
            if match is not None:
                return ForegroundApp(package=match.group("pkg"), activity=match.group("act"))
        return None

    async def _foreground_from_activity(self) -> ForegroundApp | None:
        try:
            raw = await self._run(
                ["shell", "dumpsys", "activity", "activities"], limit_s=self._dump_timeout
            )
        except MobileError:
            return None
        match = _RESUMED_RE.search(raw.decode("utf-8", errors="replace"))
        if match is None:
            return None
        return ForegroundApp(package=match.group("pkg"), activity=match.group("act"))

    async def _display_geometry(self) -> tuple[tuple[int, int] | None, int | None]:
        """问 WindowManager 当前朝向下的屏幕尺寸与旋转角；问不到返回 `(None, None)`。

        `dumpsys window displays` 的 `cur=` 就是 `input tap` 用的坐标系，比
        "拿 `wm size` 自己按旋转角换算"少一个假设（换算只在 `cur=` 缺失时才用）。

        这一条失败**不拖垮 device_info**：读不到还能退回 `wm size` 的自然尺寸——
        也就是修复之前的行为——只是此时报不出朝向，文案会如实说不知道。
        """
        try:
            raw = await self._run(
                ["shell", "dumpsys", "window", "displays"], limit_s=self._dump_timeout
            )
        except MobileError:
            return (None, None)
        return _parse_display(raw.decode("utf-8", errors="replace"))

    async def _screen_state(self) -> tuple[ScreenState, bool | None]:
        """屏幕亮不亮、是不是锁屏。两者都来自系统状态，与控件树互不相干。

        为什么每次观察都要读：控件树自己解释不了"为什么是空的"，而空树恰恰是熄屏/
        变暗时 uiautomator 的正常输出（见 `model.ScreenState` 的实测记录）。
        两次读取各自失败都只让**它自己**变成"没问到"，不影响另一个，也不让观察失败——
        设备在不在这个问题 observe 开头的 probe 已经答过了。
        """
        power, policy = await asyncio.gather(
            self._run(["shell", "dumpsys", "power"], limit_s=self._dump_timeout),
            self._run(["shell", "dumpsys", "window", "policy"], limit_s=self._dump_timeout),
            return_exceptions=True,
        )
        return (
            _parse_screen_state(_decode_or_empty(power)),
            _parse_keyguard(_decode_or_empty(policy)),
        )

    async def _run(
        self,
        args: list[str],
        *,
        limit_s: float | None = None,
        _skip_resolve: bool = False,
    ) -> bytes:
        # 所有 adb 调用都必须先确保 serial 已解析。只在 _probe() 里解析是不够的：
        # list_packages / input_text 等路径直接走 _text() -> _run()，不经过 probe，
        # 它们会把字面量 "auto" 当设备号传给 shell，报 device 'auto' not found。
        # devices 子命令本身忽略 -s，所以解析过程要跳过这一步，避免递归。
        if not _skip_resolve:
            await self._resolve_auto()
        argv = [*self._adb, "-s", self.serial, *args]
        limit = limit_s or self._timeout
        started = time.perf_counter()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise MobileError(
                ActionStatus.FAILED,
                f"找不到 adb 可执行文件：{self._adb[0]}。"
                "请安装 Android Platform-Tools，并用 UA_MOBILE_ADB_PATH 指定绝对路径",
            ) from exc
        except OSError as exc:
            raise MobileError(ActionStatus.FAILED, f"无法启动 adb：{exc}") from exc

        # 用 shield 包住 communicate：超时时被取消的是外层等待，读取任务继续跑到底，
        # 由它把管道读到 EOF 并关闭 transport。直接 wait_for(communicate()) 会在
        # Windows 上留下 "unclosed transport" 告警，而异常路径最需要干净。
        reader = asyncio.ensure_future(proc.communicate())
        try:
            out, err = await asyncio.wait_for(asyncio.shield(reader), timeout=limit)
        except TimeoutError as exc:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(reader, timeout=5)
            detail = " ".join(args[:2])
            _trace_call(argv, returncode=None, out=b"", err=b"", started=started)
            raise MobileError(
                ActionStatus.TIMEOUT,
                f"adb {detail} 超过 {limit:.0f}s 未返回，设备可能卡顿或连接不稳定（结果未知）",
            ) from exc

        if proc.returncode != 0:
            _trace_call(argv, returncode=proc.returncode, out=out, err=err, started=started)
            failure = _classify(args, err.decode("utf-8", errors="replace"))
            raise failure
        _trace_call(argv, returncode=0, out=out, err=err, started=started)
        return out

    def close(self) -> None:
        """没有需要释放的进程或连接。

        保留这个方法是为了与 Home 的 store 形状一致：将来如果产品层把 mobile
        store 也挂到 Runtime 上，`close()` 不会变成"少一个方法"的意外。
        """
        self._cache = None
        self._home = None


def _classify(args: list[str], stderr: str) -> MobileError:
    """把 adb 的失败映射成**下一步该做什么**，而不是照抄英文原文。"""
    low = stderr.lower()
    command = " ".join(args[:2])
    if "unauthorized" in low:
        return MobileError(
            ActionStatus.UNREACHABLE,
            f"设备未授权（{command}）：手机屏幕上的「允许 USB 调试」弹窗还没点",
        )
    if "offline" in low or "device still authorizing" in low:
        return MobileError(ActionStatus.UNREACHABLE, f"设备 offline（{command}）：{_tail(stderr)}")
    if "closed" in low or "connection reset" in low:
        # `error: closed` 是 adb 的典型"连接断了"，不是命令写错。
        return MobileError(ActionStatus.UNREACHABLE, f"与设备的连接已断开（{command}）：{_tail(stderr)}")
    if "no devices" in low or "device not found" in low or "not found" in low:
        return MobileError(
            ActionStatus.UNREACHABLE, f"设备不在线（{command}）：{_tail(stderr)}"
        )
    if "more than one device" in low:
        return MobileError(
            ActionStatus.FAILED,
            f"adb 匹配到多台设备（{command}）：本次调用已带 -s，说明配置的 serial 不唯一",
        )
    return MobileError(ActionStatus.FAILED, f"adb {command} 失败：{_tail(stderr)}")


def _decode_or_empty(raw: bytes | BaseException) -> str:
    """gather(return_exceptions=True) 的产物：成功就解码，失败就当空输出。

    调用方拿到空串会判成"没问到"，这正是命令失败时该有的结论——不是"亮屏"，
    也不是让整次观察失败（设备在不在，observe 开头的 probe 已经答过了）。
    """
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else ""


def _tail(text: str, limit: int = 200) -> str:
    cleaned = " ".join(text.split())
    return cleaned[-limit:] if len(cleaned) > limit else cleaned


def _parse_component(raw: str) -> str | None:
    """从 `resolve-activity --brief` 的输出里取最后一行 `pkg/act`。

    前面几行是 `priority=0 preferredOrder=0 match=0x108000 ...` 这类元信息，
    真正的结果永远是最后一行的组件名。
    """
    for line in reversed([item.strip() for item in raw.splitlines()]):
        if not line or "/" not in line or " " in line:
            continue
        package, _, activity = line.partition("/")
        if package and activity:
            return f"{package}/{activity}"
    return None


def _parse_devices(raw: bytes) -> dict[str, str]:
    rows: dict[str, str] = {}
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        # 跳过表头与 "* daemon not running; starting now at tcp:5037" 这类提示。
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        rows[parts[0]] = parts[1]
    return rows


def _parse_size(raw: str) -> tuple[int | None, int | None]:
    """`wm size` 的输出可能同时有 Physical 与 Override，**Override 才是实际生效的**。"""
    if not raw:
        return (None, None)
    found: dict[str, tuple[int, int]] = {}
    for match in _SIZE_RE.finditer(raw):
        found[match.group("kind")] = (int(match.group("w")), int(match.group("h")))
    if "Override" in found:
        return found["Override"]
    if "Physical" in found:
        return found["Physical"]
    return (None, None)


def _parse_density(raw: str) -> int | None:
    if not raw:
        return None
    found: dict[str, int] = {}
    for match in _DENSITY_RE.finditer(raw):
        found[match.group("kind")] = int(match.group("dpi"))
    return found.get("Override") or found.get("Physical")


def _oriented(
    panel: tuple[int | None, int | None], rotation: int | None
) -> tuple[int | None, int | None]:
    """面板自然尺寸 → `rotation` 朝向下的 (宽, 高)。横屏（1 / 3）时宽高互换。"""
    width, height = panel
    if width is None or height is None:
        return (None, None)
    if rotation in (1, 3):
        return (height, width)
    return (width, height)


def _parse_display(raw: str) -> tuple[tuple[int, int] | None, int | None]:
    """`dumpsys window displays` → 默认显示屏的 (当前朝向尺寸, 旋转角)。"""
    current = _DISPLAY_CUR_RE.search(raw)
    rotation = _DISPLAY_ROTATION_RE.search(raw)
    return (
        (int(current.group(1)), int(current.group(2))) if current else None,
        int(rotation.group(1)) if rotation else None,
    )


def _parse_screen_state(power_dump: str) -> ScreenState:
    """`dumpsys power` → 屏幕状态。

    三个字段按"最确定"的顺序判，因为它们**会互相矛盾**（小米平板 5 / MIUI 实测）：
    锁屏唤醒后不碰它，约 7 秒屏幕开始变暗——此时 `mWakefulness` 仍是 Awake、
    `Display Power` 仍是 ON，只有 `mUserActivitySummary` 变成 0x2；再过约 3 秒才
    Asleep / OFF。而变暗的那 3 秒里，uiautomator dump 已经只剩 SystemUI 的两个遮罩
    节点、screencap 已经是全黑图。所以：

    1. 休眠 / 息屏显示 / 屏保是终态，先判；
    2. 显示屏自己报 OFF / DOZE 时，就算 wakefulness 还没跟上，也按熄灭算；
    3. 亮着但已进入"变暗"，要单独报出来——它马上就要灭了；
    4. 其余 Awake / ON 算亮屏；字段都不认识就如实 unknown，**不默认亮屏**。
    """
    if not power_dump:
        return "unknown"
    wakefulness = _WAKEFULNESS_RE.search(power_dump)
    display_power = _DISPLAY_POWER_RE.search(power_dump)
    activity = _USER_ACTIVITY_RE.search(power_dump)

    terminal = wakefulness.group(1) if wakefulness else ""
    if terminal == "Asleep":
        return "off"
    if terminal == "Dozing":
        return "dozing"
    if terminal == "Dreaming":
        return "dreaming"

    power_state = display_power.group(1) if display_power else ""
    if power_state == "OFF":
        return "off"
    if power_state in ("DOZE", "DOZE_SUSPEND"):
        return "dozing"

    if activity is not None and int(activity.group(1), 16) & _USER_ACTIVITY_DIM:
        return "dim"
    if terminal == "Awake" or power_state == "ON":
        return "on"
    return "unknown"


def _parse_keyguard(policy_dump: str) -> bool | None:
    """`dumpsys window policy` → 锁屏是否正在显示。没有这个字段就返回 None，不猜。"""
    marker = policy_dump.find("KeyguardServiceDelegate")
    match = _KEYGUARD_SHOWING_RE.search(policy_dump[marker:] if marker >= 0 else policy_dump)
    if match is None:
        return None
    return match.group(1) == "true"


def _int_or_none(raw: str) -> int | None:
    try:
        return int(raw.strip())
    except (ValueError, AttributeError):
        return None


__all__ = ["AdbMobileStore"]
