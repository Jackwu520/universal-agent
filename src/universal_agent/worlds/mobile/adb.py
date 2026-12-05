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
import contextlib
import logging
import re
import time
from collections.abc import Sequence

from universal_agent.kernel.errors import ConfigError
from universal_agent.tools.types import ActionStatus
from universal_agent.worlds.mobile.attachments import AttachmentStore
from universal_agent.worlds.mobile.dump import parse_ui_dump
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
    UiDump,
    input_text_problem,
    launch_problem,
)

# 设备端固定的中转文件。固定路径（而不是随机名）是为了让 argv 完全静态，
# 并发由进程内的锁保证——见 `_lock`。
_DUMP_PATH = "/data/local/tmp/ua_mobile_dump.xml"

_SIZE_RE = re.compile(r"(?P<kind>Physical|Override) size:\s*(?P<w>\d+)x(?P<h>\d+)")
_DENSITY_RE = re.compile(r"(?P<kind>Physical|Override) density:\s*(?P<dpi>\d+)")
_FOCUS_RE = re.compile(
    r"mCurrentFocus=Window\{[^}]*?\s(?P<pkg>[A-Za-z0-9_.]+)/(?P<act>[A-Za-z0-9_.$]+)"
)
_FOCUSED_APP_RE = re.compile(
    r"mFocusedApp=.*?\s(?P<pkg>[A-Za-z0-9_.]+)/(?P<act>[A-Za-z0-9_.$]+)"
)
# 第二信息源：`dumpsys activity activities` 里的 `mResumedActivity`。
# 它与 `dumpsys window` 是**另一套子系统、另一组字段**，所以才有互补价值；
# 在同一份 `dumpsys window` 输出上再写一个正则不算第二个信息源。
#
# 典型行（字段顺序与数量在不同版本上并不固定，所以只锚定 ActivityRecord{ 之后
# 最后一个 `pkg/act`，中间的用户 id、hash 一律用非贪婪跳过）：
#   mResumedActivity: ActivityRecord{422dee38 u0 com.example/.UI.play.PlayActivity t14}
_RESUMED_RE = re.compile(
    r"mResumedActivity:\s*ActivityRecord\{[^}]*?\s"
    r"(?P<pkg>[A-Za-z0-9_.]+)/(?P<act>[A-Za-z0-9_.$]+)"
)

_DEVICE_INFO_TTL_S = 60.0
# 系统按键 → keycode。**没有接受任意 keycode 的参数**：那等于把"输入什么"交给模型。
_KEYCODES = {"back": "4", "home": "3"}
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
    """一台通过 adb 连接的 Android 设备。`serial` 必须显式给出。

    **不做"自动选第一台"**。多设备场景下自动选择正是点错设备的原因：
    `adb` 会给一个 `more than one device` 的错，而"聪明"的适配器会自己挑一台继续，
    于是操作打到了别人的手机上。宁可报错让人配 serial。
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
                "mobile world 需要显式配置设备序列号：UA_MOBILE_SERIAL（如 R5CT30XXXXX 或 192.168.1.23:5555）。"
                "不提供自动选择设备，避免多台设备时操作打到错误的手机上。"
            )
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
        model, version, sdk_raw, size_raw, density_raw = await asyncio.gather(
            self._text(["shell", "getprop", "ro.product.model"]),
            self._text(["shell", "getprop", "ro.build.version.release"]),
            self._text(["shell", "getprop", "ro.build.version.sdk"]),
            self._text(["shell", "wm", "size"]),
            self._text(["shell", "wm", "density"]),
        )

        # 退出码 0 但型号为空，说明连上的东西不像是正常设备（或 ROM 异常）。
        # 这种情况报 FAILED 而不是返回一个"型号未知"的假成功。
        if not model:
            raise MobileError(
                ActionStatus.FAILED,
                "adb 返回了空的产品型号（getprop 输出为空），设备可能处于异常状态，命令结果不可信",
            )

        width, height = _parse_size(size_raw)
        info = DeviceInfo(
            serial=self.serial,
            model=model,
            android_version=version or None,
            sdk=_int_or_none(sdk_raw),
            width=width,
            height=height,
            density=_parse_density(density_raw),
            connection=ConnectionKind.TCP if ":" in self.serial else ConnectionKind.USB,
            state=state,
        )
        self._cache = (time.time(), info)
        return info

    async def observe(self) -> MobileSnapshot:
        info = await self.device_info()
        async with self._lock:
            xml = await self._dump_xml()
            foreground = await self._foreground()

        dump: UiDump = parse_ui_dump(
            xml, max_nodes=self._dump_max_nodes, max_text=self._dump_max_text
        )
        # `wm size` 拿不到时用 dump 根节点的 bounds 兜底：两者都是屏幕像素，
        # 而"分辨率未知"会让模型无法判断坐标是否合理。
        width = info.width if info.width is not None else dump.width
        height = info.height if info.height is not None else dump.height
        device = info.model_copy(update={"width": width, "height": height})

        return MobileSnapshot(
            device=device,
            foreground=foreground,
            nodes=dump.nodes,
            total_nodes=dump.total_nodes,
            truncated=dump.truncated,
            captured_at=time.time(),
        )

    async def screenshot(self) -> ScreenshotRef:
        # 先确认设备在，再抓屏：设备掉线时 screencap 会卡到超时，
        # 报 TIMEOUT（"结果未知"）远不如报 UNREACHABLE（"去插线"）有用。
        await self._probe()
        async with self._lock:
            data = await self._run(
                ["exec-out", "screencap", "-p"],
                limit_s=self._dump_timeout,
            )
        return self._attachments.save_png(data)

    async def tap(self, x: int, y: int) -> None:
        """点一下 (x, y)。

        参数是 int，格式化进**固定长度**的 argv；不存在把字符串拼进命令的路径。
        返回前会让界面稳定下来，这样调用方紧接着抓的快照不会抓在动画中间。
        """
        await self._probe()
        await self._run(["shell", "input", "tap", str(int(x)), str(int(y))])
        await self._settle()

    async def press_key(self, key: KeyName) -> None:
        """按系统键。只接受 back / home，其它键名在类型层就被拒绝。"""
        code = _KEYCODES.get(key)
        if code is None:
            raise MobileError(
                ActionStatus.FAILED, f"不支持的系统按键 {key!r}；只支持 back / home"
            )
        await self._probe()
        await self._run(["shell", "input", "keyevent", code])
        await self._settle()

    async def input_text(self, text: str) -> None:
        """往**当前焦点控件**输入一段 ASCII 文本。

        **不装输入法、不改默认 IME。** 走的是 `input text`，所以只支持 ASCII。
        中文需要设备端有一个能接收广播的输入法（uiautomator2 那个 MIT 的 APK 提供
        `ADB_KEYBOARD_INPUT_TEXT`），那是另一档决策，本轮明确不做。

        第 2 段是这一层唯一被允许的"转换"：空格 → `%s`。这是 Android `input text`
        自己的约定，设备端会把它还原成空格，所以不算改字。除此之外**一个字符都不改**。

        字符域由 `model.input_text_problem` 判定，不合规直接抛，**一个字节都不发**
        ——在设备上输入一半再报错，比什么都不输入更难收拾。
        """
        problem = input_text_problem(text)
        if problem is not None:
            raise MobileError(ActionStatus.FAILED, problem)
        await self._probe()
        await self._run(["shell", "input", "text", text.replace(" ", "%s")])
        await self._settle()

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
        await self._run(
            ["shell", "uiautomator", "dump", _DUMP_PATH], limit_s=self._dump_timeout
        )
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

    async def _run(
        self,
        args: list[str],
        *,
        limit_s: float | None = None,
    ) -> bytes:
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


def _int_or_none(raw: str) -> int | None:
    try:
        return int(raw.strip())
    except (ValueError, AttributeError):
        return None


__all__ = ["AdbMobileStore"]
