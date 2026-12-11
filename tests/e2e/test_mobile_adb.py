"""`AdbMobileStore` 的适配器测试：用**真的假 adb**，不 mock `create_subprocess_exec`。

为什么不用 mock：mock 掉 subprocess 只能证明"我调用了一个我想象中的接口"。
放一个真可执行文件在 `tmp_path`，让它把自己的 argv 记下来、按场景输出预设内容，
就能同时验证三件事：**参数传对了、输出解析对了、失败映射对了**。

仍然要说清楚：这一组用例不需要手机，所以它证明的是"适配器逻辑对"，
**不证明真机能连**。真机验收只能靠插线跑（报告里单列）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path

import pytest

from universal_agent.agent.kernel.exceptions.errors import ConfigError
from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.mobile.providers.adb import AdbMobileStore
from universal_agent.extensions.worlds.mobile.resources.attachments import AttachmentStore
from universal_agent.extensions.worlds.mobile.resources.model import (
    ConnectionKind,
    DeviceState,
    MobileError,
)

# 一个可执行的"假 adb"：记录 argv，按 scenario 文件的内容输出。
# 用 __LOG__ / __SCENARIO__ 两个占位符注入真实路径（Windows 路径里有反斜杠，
# 直接拼进源码会踩转义）。
_FAKE_ADB = r'''
import json
import os
import pathlib
import struct
import sys
import time
import zlib

log = pathlib.Path(__LOG__)
scenario_file = pathlib.Path(__SCENARIO__)
scenario = scenario_file.read_text(encoding="utf-8").strip()

argv = sys.argv[1:]
log.mkdir(parents=True, exist_ok=True)
(log / (str(time.time_ns()) + "-" + str(os.getpid()) + ".json")).write_text(
    json.dumps(argv, ensure_ascii=False), encoding="utf-8"
)

serial = argv[1] if len(argv) > 1 and argv[0] == "-s" else ""
rest = argv[2:] if serial else argv

# 握手标志：用"文件是否存在"表达"已经调用过一次"。
# 不用计数器——并发的假 adb 同时读写一个计数文件必然出现空读与覆盖，
# 而"存在即已发生"是幂等的，多个进程同时判定为 false 也不影响结论。
handshake_flag = log.parent / "first_call_done"

XML = """<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="__ROTATION__"><node index="0" text="" class="android.widget.FrameLayout" package="com.android.settings" bounds="[0,0][__W__][__H__]"><node index="0" text="设置" class="android.widget.TextView" bounds="[60,120][400,190]" /><node index="1" text="WLAN" resource-id="com.android.settings:id/switch_widget" class="android.widget.Switch" clickable="true" bounds="[760,520][1020,610]" /><node index="2" text="" class="android.widget.FrameLayout" bounds="[0,0][10,10]" /></node></hierarchy>"""

# —— 以下三段都是真机输出（小米平板 5 / MIUI V130 / Android 11）的节选 ——
# `dumpsys window displays`：横屏平板。`cur` 才是 input tap 用的坐标系。
DISPLAYS_LANDSCAPE = (
    "WINDOW MANAGER DISPLAY CONTENTS (dumpsys window displays)\n"
    "  Display: mDisplayId=0 stacks=5\n"
    "    init=1600x2560 360dpi cur=2560x1600 app=2560x1564 rng=1600x1504-2560x2464\n"
    "    mRotation=1 mDeferredRotationPauseCount=0\n"
)
DISPLAYS_PORTRAIT = (
    "WINDOW MANAGER DISPLAY CONTENTS (dumpsys window displays)\n"
    "  Display: mDisplayId=0 stacks=5\n"
    "    init=720x1600 420dpi cur=720x1600 app=720x1536 rng=540x960-720x1440\n"
    "    mRotation=0 mDeferredRotationPauseCount=0\n"
)
# 锁屏唤醒后不碰它，第 7~10 秒：wakefulness 还是 Awake，但已经进入变暗。
POWER_ON = (
    "  mWakefulness=Awake\n  mWakefulnessChanging=false\n  mStayOn=false\n"
    "  mWakeLockSummary=0x0\n  mUserActivitySummary=0x1\n"
    "Display Power: state=ON\n"
)
POWER_DIM = POWER_ON.replace("mUserActivitySummary=0x1", "mUserActivitySummary=0x2")
POWER_OFF = (
    "  mWakefulness=Asleep\n  mWakefulnessChanging=false\n  mStayOn=false\n"
    "  mWakeLockSummary=0x0\n  mUserActivitySummary=0x0\n"
    "Display Power: state=OFF\n"
)
POWER_DOZING = POWER_OFF.replace("mWakefulness=Asleep", "mWakefulness=Dozing").replace(
    "state=OFF", "state=DOZE"
)
POWER_DREAMING = (
    "  mWakefulness=Dreaming\n  mWakefulnessChanging=false\n  mStayOn=false\n"
    "  mWakeLockSummary=0x16\n  mUserActivitySummary=0x4\n"
    "Display Power: state=ON\n"
)
POWER_STATES = {
    "screen_dim": POWER_DIM,
    "screen_off": POWER_OFF,
    "screen_doze": POWER_DOZING,
    "screen_dream": POWER_DREAMING,
    # 定制 ROM 的字段不认识：必须判成"没问到"，不能默认亮屏。
    "screen_garbage": "  mPowerState=SOMETHING_ELSE\n",
}
POLICY_UNLOCKED = (
    "WINDOW MANAGER POLICY STATE (dumpsys window policy)\n"
    "    mSafeMode=false mSystemReady=true mSystemBooted=true\n"
    "    mShowingDream=false\n"
    "    KeyguardServiceDelegate\n"
    "      showing=false\n"
    "      showingAndNotOccluded=true\n"
    "      inputRestricted=false\n"
    "      secure=true\n"
    "      KeyguardStateMonitor\n"
    "        mIsShowing=false\n"
)
POLICY_KEYGUARD = POLICY_UNLOCKED.replace("showing=false", "showing=true").replace(
    "mIsShowing=false", "mIsShowing=true"
)
# Android 11 起没有 mResumedActivity: 这一行了（Android 10 才有）。
RESUMED_ANDROID11 = (
    "    mLastPausedActivity: ActivityRecord{c00645e u0 com.android.settings/.Settings$WifiSettingsActivity t134}\n"
    "  Resumed activities in task display areas (from top to bottom):\n"
    "    Resumed: ActivityRecord{74f29fc u0 com.miui.home/.launcher.Launcher t2}\n"
    "  ResumedActivity: ActivityRecord{74f29fc u0 com.miui.home/.launcher.Launcher t2}\n"
)


def out(text):
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.buffer.flush()


def png(width, height):
    row = b"\x00" + bytes((10, 20, 30)) * width
    raw = row * height

    def chunk(kind, payload):
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


if scenario == "slow":
    time.sleep(5)
    raise SystemExit(0)

if rest[:1] == ["devices"]:
    # `auto` 是解析指令，不是设备号。真机的 adb devices 会列出真实 serial，
    # 假 adb 这里用一个固定值代替，才能验证"选中了谁"。
    shown = "AUTO999" if serial == "auto" else serial
    if scenario == "absent":
        out("List of devices attached\n\n")
    elif scenario == "other":
        out("List of devices attached\nOTHER999\tdevice usb:2-1\n")
    elif scenario == "multi":
        out("List of devices attached\nAUTO999\tdevice usb:1-1\nOTHER999\tdevice usb:2-1\n")
    elif scenario == "unauthorized":
        out("List of devices attached\n" + shown + "\tunauthorized\n")
    elif scenario == "authorizing":
        out("List of devices attached\n" + shown + "\tauthorizing\n")
    elif scenario == "handshake":
        # 真机上观测到的竞态：adb server 刚起，第一次 devices 是 authorizing，
        # 一秒后同一个 serial 就变成 device。
        first = not handshake_flag.exists()
        handshake_flag.write_text("1", encoding="utf-8")
        state = "authorizing" if first else "device"
        out("List of devices attached\n" + shown + "\t" + state + "\n")
    elif scenario == "offline":
        out("List of devices attached\n" + shown + "\toffline\n")
    else:
        out("List of devices attached\n" + shown + "\tdevice usb:1-1 product:test model:Pixel_7\n")
    raise SystemExit(0)

if scenario == "fail":
    sys.stderr.write("error: closed\n")
    raise SystemExit(1)

if rest[:4] == ["shell", "cmd", "package", "resolve-activity"]:
    if scenario == "nohome":
        out("")
    elif scenario in ("launch_monkey", "no_package"):
        # 解析不到 launcher activity → 调用方应退到 monkey。
        out("")
    elif scenario == "resolve_wrong_package":
        # 系统把 intent 兜底到了别的包：不能拿它去启动。
        out(
            "priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=true\n"
            "com.android.launcher3/.Launcher\n"
        )
    elif scenario in ("launch_ok", "launch_error", "launch_slow", "launch_denied"):
        out(
            "priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=true\n"
            "com.android.settings/.Settings\n"
        )
    else:
        out(
            "priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=true\n"
            "com.huawei.android.launcher/.unihome.UniHomeLauncher\n"
        )
    raise SystemExit(0)

if rest[:4] == ["shell", "cmd", "package", "list"]:
    # `cmd package list packages`：每行一个 `package:<name>`。
    out(
        "package:com.android.settings\n"
        "package:com.huawei.browser\n"
        "package:com.tencent.mm\n"
    )
    raise SystemExit(0)

if rest[:3] == ["shell", "am", "broadcast"]:
    # 广播成功时设备只回这两行，没有别的输出。
    out("Broadcasting: Intent { act=" + rest[4] + " }\nBroadcast completed: result=0\n")
    raise SystemExit(0)

if rest[:2] == ["shell", "am"]:
    if scenario == "launch_error":
        # 真机上 activity 不存在时退出码是 0，错误只在 stdout：
        # 只看退出码就会把这次失败报成"启动成功"。
        out(
            "Starting: Intent { act=android.intent.action.MAIN cmp=com.android.settings/.Settings }\n"
            "Error type 3\n"
            "Error: Activity class {com.android.settings/com.android.settings.Settings} does not exist.\n"
        )
    elif scenario == "launch_denied":
        out("java.lang.SecurityException: Permission Denial: starting Intent\n")
    else:
        out(
            "Starting: Intent { act=android.intent.action.MAIN cmp=com.android.settings/.Settings }\n"
        )
    raise SystemExit(0)

if rest[:2] == ["shell", "monkey"]:
    if scenario == "no_package":
        # monkey 用这句话表达"没有可启动入口"，退出码常常是 0。
        out("** No activities found to run, monkey aborted.\n")
    else:
        out("Events injected: 1\n")
    raise SystemExit(0)

if rest[:2] == ["shell", "input"]:
    # input tap / keyevent / text 成功时本来就没有输出。
    out("")
    raise SystemExit(0)

if rest[:2] == ["shell", "getprop"]:
    values = {
        "ro.product.model": "Pixel 7",
        "ro.build.version.release": "14",
        "ro.build.version.sdk": "34",
    }
    out(values.get(rest[2], "") + "\n")
    raise SystemExit(0)

if rest[:5] == ["shell", "settings", "get", "secure", "default_input_method"]:
    # 设备端当前输入法。只有 adbkeyboard 这个场景才代表"能打非 ASCII"。
    if scenario == "adbkeyboard":
        out("com.android.adbkeyboard/.AdbIME\n")
    else:
        out("com.baidu.input_huawei/.ImeService\n")
    raise SystemExit(0)

if rest[:2] == ["shell", "wm"]:
    if rest[2] == "size":
        if scenario == "landscape":
            # 小米平板 5：wm size 只报自然（竖屏）尺寸，没有 Override。
            out("Physical size: 1600x2560\n")
        else:
            out("Physical size: 1080x2400\nOverride size: 720x1600\n")
    elif scenario == "landscape":
        out("Physical density: 360\n")
    else:
        out("Physical density: 420\n")
    raise SystemExit(0)

if rest[:4] == ["shell", "dumpsys", "window", "displays"]:
    if scenario == "displays_fail":
        sys.stderr.write("error: closed\n")
        raise SystemExit(1)
    if scenario == "no_display_info":
        out("WINDOW MANAGER DISPLAY CONTENTS (dumpsys window displays)\n  (no display)\n")
    elif scenario == "landscape":
        out(DISPLAYS_LANDSCAPE)
    else:
        out(DISPLAYS_PORTRAIT)
    raise SystemExit(0)

if rest[:3] == ["shell", "dumpsys", "power"]:
    if scenario == "power_fail":
        sys.stderr.write("error: closed\n")
        raise SystemExit(1)
    out(POWER_STATES.get(scenario, POWER_ON))
    raise SystemExit(0)

if rest[:4] == ["shell", "dumpsys", "window", "policy"]:
    if scenario == "policy_fail":
        sys.stderr.write("error: closed\n")
        raise SystemExit(1)
    if scenario == "no_keyguard_field":
        # 没有 KeyguardServiceDelegate、也没有 showing= 的 ROM。
        out("WINDOW MANAGER POLICY STATE (dumpsys window policy)\n    mSafeMode=false\n")
    elif scenario == "keyguard":
        out(POLICY_KEYGUARD)
    else:
        out(POLICY_UNLOCKED)
    raise SystemExit(0)

if rest[:2] == ["shell", "dumpsys"]:
    is_window = rest[2:3] == ["window"]
    is_activity = rest[2:4] == ["activity", "activities"]
    if is_window:
        if scenario == "window_fail":
            # 第一信息源自己挂了：必须退到第二源，而不是让整次观察失败。
            sys.stderr.write("error: closed\n")
            raise SystemExit(1)
        if scenario in ("activity_only", "no_foreground", "resumed_android11"):
            # 定制 ROM：只打印锁屏/ dream 状态，没有 mCurrentFocus 与 mFocusedApp。
            out("  mDreamingLockscreen=true\n  mShowingDream=false\n")
            raise SystemExit(0)
        if scenario == "launch_no_effect":
            # am start 返回成功，但前台确实没变：用来覆盖"等满仍没切过去"。
            out("  mCurrentFocus=Window{1a2b3c u0 com.fake.launcher/.Home}\n")
            raise SystemExit(0)
        out("  mCurrentFocus=Window{1a2b3c u0 com.android.settings/com.android.settings.homepage.SettingsHomepageActivity}\n")
        raise SystemExit(0)
    if is_activity:
        if scenario == "no_foreground":
            out("  mFocusedActivity: null\n")
            raise SystemExit(0)
        if scenario == "resumed_android11":
            out(RESUMED_ANDROID11)
            raise SystemExit(0)
        out("  mResumedActivity: ActivityRecord{422dee38 u0 com.android.settings/.Settings t14}\n")
        raise SystemExit(0)
    out("")
    raise SystemExit(0)

if rest[:2] == ["shell", "uiautomator"]:
    if scenario in ("dump_flaky", "dump_always_fails"):
        flag = log.parent / "dump_failed_once"
        if scenario == "dump_always_fails" or not flag.exists():
            flag.write_text("1", encoding="utf-8")
            # 真机上的表现：退出码 1，stdout 为空，stderr 只有与主题资源有关的噪声。
            sys.stderr.write("ERROR: could not get idle state.\n")
            raise SystemExit(1)
    out("UI hierchary dumped to: /data/local/tmp/ua_mobile_dump.xml\n")
    raise SystemExit(0)

if rest[:2] == ["exec-out", "cat"]:
    if scenario == "landscape":
        # 设备在这 60 秒缓存期内被转成了横屏：这一次 dump 自带的旋转角是 1。
        xml = XML.replace("__ROTATION__", "1").replace("__W__", "2560").replace("__H__", "1564")
    else:
        xml = XML.replace("__ROTATION__", "0").replace("__W__", "720").replace("__H__", "1600")
    out(xml)
    raise SystemExit(0)

if rest[:2] == ["exec-out", "screencap"]:
    if scenario == "badpng":
        out("error: cannot take screenshot\n")
    else:
        sys.stdout.buffer.write(png(3, 2))
        sys.stdout.buffer.flush()
    raise SystemExit(0)

sys.stderr.write("fake adb: unhandled argv " + " ".join(rest) + "\n")
raise SystemExit(2)
'''


def _fake_adb(tmp_path: Path, scenario: str) -> list[str]:
    script = tmp_path / "fake_adb.py"
    log = tmp_path / "argv"
    scenario_file = tmp_path / "scenario.txt"
    scenario_file.write_text(scenario, encoding="utf-8")
    script.write_text(
        _FAKE_ADB.replace("__LOG__", repr(str(log))).replace("__SCENARIO__", repr(str(scenario_file))),
        encoding="utf-8",
    )
    return [sys.executable, str(script)]


def _store(tmp_path: Path, scenario: str, *, serial: str = "R5CT30TEST", timeout_s: float = 5.0) -> AdbMobileStore:
    # 同一个用例里要跑多个场景时，调用方会传 `tmp_path / 场景名`：这里负责把目录建出来。
    tmp_path.mkdir(parents=True, exist_ok=True)
    return AdbMobileStore(
        serial,
        adb_path=_fake_adb(tmp_path, scenario),
        timeout_s=timeout_s,
        attachments=AttachmentStore(tmp_path / "attachments", workspace_root=tmp_path),
    )


def _argv_log(tmp_path: Path) -> list[list[str]]:
    # 每个假 adb 进程写自己的文件（进程间共用一个 append 文件会互相覆盖），
    # 文件名以 time_ns 开头，排序即调用顺序。
    files = sorted((tmp_path / "argv").glob("*.json"), key=lambda item: item.name)
    return [json.loads(item.read_text(encoding="utf-8")) for item in files]


async def test_device_info_parses_props_and_prefers_override_size(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok")
    info = await store.device_info()

    assert info.model == "Pixel 7"
    assert info.android_version == "14"
    assert info.sdk == 34
    # Override size 才是实际生效的分辨率；只看 Physical 会让坐标算错。
    assert (info.width, info.height) == (720, 1600)
    assert info.density == 420
    assert info.connection is ConnectionKind.USB
    assert info.state is DeviceState.DEVICE
    # 第一条命令必须是带 -s 的设备列表：不先确认设备在，后面的输出都不可信。
    assert _argv_log(tmp_path)[0] == ["-s", "R5CT30TEST", "devices", "-l"]


async def test_wifi_serial_is_detected_as_tcp(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok", serial="192.168.1.23:5555")
    info = await store.device_info()
    assert info.connection is ConnectionKind.TCP


async def test_adb_argv_is_static_so_shell_metacharacters_cannot_execute(tmp_path: Path) -> None:
    """serial 里带 `;` 也必须原样作为**一个** argv 元素传下去，不能被 shell 解释。"""
    hostile = "R5CT30; rm -rf /"
    store = _store(tmp_path, "absent", serial=hostile)
    with pytest.raises(MobileError):
        await store.device_info()

    first = _argv_log(tmp_path)[0]
    assert first[1] == hostile
    assert first == ["-s", hostile, "devices", "-l"]


async def test_missing_serial_is_unreachable_and_names_the_target(tmp_path: Path) -> None:
    store = _store(tmp_path, "absent")
    with pytest.raises(MobileError) as exc:
        await store.device_info()
    assert exc.value.status is ActionStatus.UNREACHABLE
    assert "R5CT30TEST" in exc.value.message


async def test_another_device_does_not_get_picked_automatically(tmp_path: Path) -> None:
    """列表里有别的设备时**必须报错**，绝不"顺手用那一台"。"""
    store = _store(tmp_path, "other")
    with pytest.raises(MobileError) as exc:
        await store.observe()
    assert exc.value.status is ActionStatus.UNREACHABLE
    assert "OTHER999" in exc.value.message


async def test_unauthorized_hints_at_the_phone_dialog(tmp_path: Path) -> None:
    store = _store(tmp_path, "unauthorized")
    with pytest.raises(MobileError) as exc:
        await store.device_info()
    assert exc.value.status is ActionStatus.UNREACHABLE
    assert "允许" in exc.value.message


async def test_offline_state_is_unreachable(tmp_path: Path) -> None:
    store = _store(tmp_path, "offline")
    with pytest.raises(MobileError) as exc:
        await store.device_info()
    assert exc.value.status is ActionStatus.UNREACHABLE
    assert "offline" in exc.value.message


async def test_hung_command_becomes_timeout_not_failure(tmp_path: Path) -> None:
    store = _store(tmp_path, "slow", timeout_s=0.4)
    with pytest.raises(MobileError) as exc:
        await store.device_info()
    assert exc.value.status is ActionStatus.TIMEOUT


async def test_closed_connection_maps_to_unreachable(tmp_path: Path) -> None:
    store = _store(tmp_path, "fail")
    with pytest.raises(MobileError) as exc:
        await store.device_info()
    assert exc.value.status is ActionStatus.UNREACHABLE
    assert "断开" in exc.value.message


async def test_missing_adb_binary_is_an_actionable_failure(tmp_path: Path) -> None:
    store = AdbMobileStore(
        "R5CT30TEST",
        adb_path=str(tmp_path / "no-such-adb"),
        attachments=AttachmentStore(tmp_path / "a", workspace_root=tmp_path),
    )
    with pytest.raises(MobileError) as exc:
        await store.device_info()
    assert exc.value.status is ActionStatus.FAILED
    assert "UA_MOBILE_ADB_PATH" in exc.value.message


async def test_empty_serial_is_rejected_at_construction(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        AdbMobileStore(
            "   ",
            adb_path="adb",
            attachments=AttachmentStore(tmp_path / "a", workspace_root=tmp_path),
        )


async def test_observe_parses_foreground_and_filters_layout_nodes(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok")
    snapshot = await store.observe()

    assert snapshot.foreground is not None
    assert snapshot.foreground.package == "com.android.settings"
    assert "SettingsHomepageActivity" in snapshot.foreground.activity
    assert [node.text for node in snapshot.nodes if node.text] == ["设置", "WLAN"]
    # 4 个原始节点里有一个纯 FrameLayout 被过滤。
    assert snapshot.total_nodes == 4
    assert snapshot.device.width == 720
    # 设备信息被缓存：observe 不应把 getprop 再跑一遍。
    calls = [argv[2] for argv in _argv_log(tmp_path)]
    assert calls.count("devices") == 1


async def test_screenshot_saves_png_and_returns_reference(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok")
    ref = await store.screenshot()

    assert (ref.width, ref.height) == (3, 2)
    assert len(ref.sha256) == 64
    saved = tmp_path / ref.path
    assert saved.is_file()
    assert saved.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


async def test_non_png_screencap_output_is_rejected(tmp_path: Path) -> None:
    """`screencap` 返回 0 但 stdout 是错误文本——这类"假成功"必须被内容校验拦住。"""
    store = _store(tmp_path, "badpng")
    with pytest.raises(MobileError) as exc:
        await store.screenshot()
    assert exc.value.status is ActionStatus.FAILED
    assert "PNG" in exc.value.message


async def test_transient_authorizing_is_retried_then_succeeds(tmp_path: Path) -> None:
    """真机上撞到的竞态：daemon 刚起时第一次 devices 报 authorizing，随后才是 device。

    这种情况立刻报"用户没授权"是错的——用户可能一秒前刚点过允许。
    """
    store = _store(tmp_path, "handshake")
    info = await store.device_info()

    assert info.model == "Pixel 7"
    devices_calls = [argv for argv in _argv_log(tmp_path) if argv[2] == "devices"]
    assert len(devices_calls) == 2


async def test_persistent_authorizing_retries_are_bounded(tmp_path: Path) -> None:
    store = _store(tmp_path, "authorizing")
    with pytest.raises(MobileError) as exc:
        await store.device_info()

    assert exc.value.status is ActionStatus.UNREACHABLE
    assert "允许" in exc.value.message
    # 有界重试：3 次就停，不会无限等一下去。
    devices_calls = [argv for argv in _argv_log(tmp_path) if argv[2] == "devices"]
    assert len(devices_calls) == 3


# —— M1 写操作：argv 必须完全固定 ——


async def test_tap_argv_is_fixed(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok")
    await store.tap(540, 1200)

    argv = next(item for item in _argv_log(tmp_path) if item[2:4] == ["shell", "input"])
    # 坐标只以**独立的 argv 元素**出现，不存在拼进一条命令的可能。
    assert argv == ["-s", "R5CT30TEST", "shell", "input", "tap", "540", "1200"]


async def test_press_key_maps_to_fixed_keycodes(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok")
    await store.press_key("back")
    await store.press_key("home")

    keys = [
        item
        for item in _argv_log(tmp_path)
        if item[2:4] == ["shell", "input"] and "keyevent" in item
    ]
    assert keys == [
        ["-s", "R5CT30TEST", "shell", "input", "keyevent", "4"],
        ["-s", "R5CT30TEST", "shell", "input", "keyevent", "3"],
    ]


async def test_unknown_key_is_rejected_without_touching_adb(tmp_path: Path) -> None:
    """键名是闭集：`volume_mute` 是真实存在的 Android 键，但我们没开这个口子。

    刻意用一个**合法但不在白名单里**的键名，而不是一个瞎编的字符串——
    要证明的是"闭集拒绝"，不是"拼错了"。
    """
    store = _store(tmp_path, "ok")
    with pytest.raises(MobileError) as exc:
        await store.press_key("volume_mute")  # type: ignore[arg-type]

    assert exc.value.status is ActionStatus.FAILED
    assert "不支持的系统按键" in exc.value.message
    # 连 adb 都没被调用：键名校验发生在最前面。
    assert not (tmp_path / "argv").exists()


async def test_home_component_is_parsed_from_resolve_activity(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok")
    assert await store.home_component() == "com.huawei.android.launcher/.unihome.UniHomeLauncher"
    # 缓存：第二次不该再打一次 adb。
    assert await store.home_component() == "com.huawei.android.launcher/.unihome.UniHomeLauncher"
    calls = [item for item in _argv_log(tmp_path) if "resolve-activity" in item]
    assert len(calls) == 1


async def test_home_component_returns_none_when_unresolvable(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok")
    store._home = None
    store._adb = _fake_adb(tmp_path, "nohome")
    assert await store.home_component() is None


# —— M1 第二阶段：swipe ——


async def test_swipe_argv_is_fixed(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok")
    await store.swipe(540, 1800, 540, 900, 300)

    argv = next(item for item in _argv_log(tmp_path) if item[2:4] == ["shell", "input"])
    assert argv == [
        "-s",
        "R5CT30TEST",
        "shell",
        "input",
        "swipe",
        "540",
        "1800",
        "540",
        "900",
        "300",
    ]


async def test_swipe_formats_every_number_as_an_int(tmp_path: Path) -> None:
    """`input swipe` 不认 "300.0"。类型提示在运行时不存在，所以 store 里必须自己 int()。"""
    store = _store(tmp_path, "ok")
    await store.swipe(540.0, 1800.0, 540.0, 900.0, 300.0)  # type: ignore[arg-type]

    argv = next(item for item in _argv_log(tmp_path) if item[2:4] == ["shell", "input"])
    assert argv[-5:] == ["540", "1800", "540", "900", "300"]


async def test_swipe_waits_until_two_dumps_agree(tmp_path: Path) -> None:
    """判据是"连续两次内容一致"，所以最小代价就是两次 dump；一次都不够。"""
    store = _store(tmp_path, "ok")
    delivery = await store.swipe(540, 1800, 540, 900, 300)

    assert delivery.stable is True
    assert delivery.samples == 2
    assert delivery.waited_ms >= 0
    dumps = [item for item in _argv_log(tmp_path) if item[2:4] == ["shell", "uiautomator"]]
    assert len(dumps) == 2


async def test_swipe_maps_disconnect_to_unreachable(tmp_path: Path) -> None:
    store = _store(tmp_path, "fail")
    with pytest.raises(MobileError) as exc:
        await store.swipe(540, 1800, 540, 900, 300)

    assert exc.value.status is ActionStatus.UNREACHABLE
    assert "断开" in exc.value.message


# —— 前台组件：两个信息源 ——
#
# 这四条守的是"两个保险"到底是不是两个：以前两个正则跑在同一份 `dumpsys window`
# 输出上，ROM 不打印 mCurrentFocus 时它们一起失效。


async def test_foreground_prefers_dumpsys_window(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok")
    snapshot = await store.observe()

    assert snapshot.foreground is not None
    assert snapshot.foreground.activity.endswith("SettingsHomepageActivity")
    # 第一源成功时**不应该**再去问第二源：多一次 dumpsys 是白花的 1~2 秒。
    assert not [
        item for item in _argv_log(tmp_path) if item[2:4] == ["shell", "activity"]
    ]


async def test_foreground_falls_back_to_mresumed_activity(tmp_path: Path) -> None:
    """第一源没有任何焦点字段时，必须用 `dumpsys activity activities` 补上。"""
    store = _store(tmp_path, "activity_only")
    snapshot = await store.observe()

    assert snapshot.foreground is not None
    assert snapshot.foreground.package == "com.android.settings"
    assert snapshot.foreground.activity == ".Settings"
    # 两个源都真的被问过，顺序是 window 先、activity 后
    # （observe 里另外读屏幕状态与显示几何的 dumpsys 不在此列）。
    asked = [
        item[4]
        for item in _argv_log(tmp_path)
        if (
            item[3:5] == ["dumpsys", "window"]
            and item[5:6] not in (["policy"], ["displays"])
        )
        or item[3:5] == ["dumpsys", "activity"]
    ]
    assert asked == ["window", "activity"]


async def test_foreground_falls_back_on_android11_resumed_format(tmp_path: Path) -> None:
    """Android 11 没有 `mResumedActivity:` 这一行了，第二信息源必须认新的写法。

    小米平板 5 真机输出：只认 Android 10 的 `mResumedActivity:` 时，这台设备上
    第二信息源是静默失效的——第一源拿不到焦点就只剩"前台未知"。
    """
    store = _store(tmp_path, "resumed_android11")
    snapshot = await store.observe()

    assert snapshot.foreground is not None
    assert snapshot.foreground.component == "com.miui.home/.launcher.Launcher"


async def test_foreground_is_unknown_when_both_sources_fail(tmp_path: Path) -> None:
    """两个源都给不出有效组件：如实 None，**不猜一个包名**。"""
    store = _store(tmp_path, "no_foreground")
    snapshot = await store.observe()

    assert snapshot.foreground is None


async def test_foreground_falls_back_when_window_command_errors(tmp_path: Path) -> None:
    """第一源命令本身失败（连接被关）时也要退到第二源，而不是整次观察报错。"""
    store = _store(tmp_path, "window_fail")
    snapshot = await store.observe()

    assert snapshot.foreground is not None
    assert snapshot.foreground.activity == ".Settings"


async def test_foreground_ignores_unrecognised_output_format(tmp_path: Path) -> None:
    """输出格式不认识（既无焦点窗也无 ActivityRecord）时返回 None，不抛、不猜。"""
    store = _store(tmp_path, "no_foreground")
    # 这一条同时覆盖"两个源都返回了内容，但内容里没有可解析的组件"。
    assert await store._foreground() is None


# —— 文本输入 ——


async def test_input_text_encodes_space_as_percent_s(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok")
    await store.input_text("hello world")

    argv = next(item for item in _argv_log(tmp_path) if item[2:5] == ["shell", "input", "text"])
    # `adb shell` 会把 argv 用空格拼成一个字符串发给设备端，空格必须写成 %s，
    # 否则会被设备端拆成两个参数，而 `input text` 只取第一个。
    assert argv[-1] == "hello%sworld"


@pytest.mark.parametrize(
    "text",
    [
        "Hello",
        "abc123",
        "a.b,c:d@e_f-g+h=i/j",
        "ok  ",
        "x",
    ],
)
async def test_input_text_accepts_ascii_letters_digits_and_safe_punct(
    tmp_path: Path, text: str
) -> None:
    store = _store(tmp_path, "ok")
    await store.input_text(text)  # 不抛就是接受

    argv = next(item for item in _argv_log(tmp_path) if item[2:5] == ["shell", "input", "text"])
    # 只做空格→%s 这一种转换，其余字符原样传下去，不静默改写。
    assert argv[-1] == text.replace(" ", "%s")


@pytest.mark.parametrize(
    "text",
    [
        "",           # 空串
        "你好",        # 中文
        "café",       # 非 ASCII 拉丁字母
        "a;reboot",   # 设备端 sh 会用 ; 拆命令
        "a&&b",
        "a|b",
        "$(id)",
        "a`id`",
        "100%",       # % 在 input text 里有特殊含义
    ],
)
async def test_input_text_rejects_unsupported_characters_without_sending_anything(
    tmp_path: Path, text: str
) -> None:
    store = _store(tmp_path, "ok")
    with pytest.raises(MobileError) as exc:
        await store.input_text(text)

    assert exc.value.status is ActionStatus.FAILED
    # 一个字节都不该发出去：非法输入不能"先发一半再报错"。
    assert not [
        item for item in _argv_log(tmp_path) if item[2:5] == ["shell", "input", "text"]
    ]


async def test_input_text_rejects_over_limit_text(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok")
    with pytest.raises(MobileError) as exc:
        await store.input_text("a" * 201)

    assert exc.value.status is ActionStatus.FAILED
    assert "上限" in exc.value.message


async def test_input_text_maps_disconnect_to_unreachable(tmp_path: Path) -> None:
    store = _store(tmp_path, "fail")
    with pytest.raises(MobileError) as exc:
        await store.input_text("hello")

    assert exc.value.status is ActionStatus.UNREACHABLE


async def test_input_text_uses_adb_keyboard_broadcast_when_the_ime_supports_unicode(
    tmp_path: Path,
) -> None:
    """装了 ADB Keyboard 就走广播：中文原样提交，不经过 `input text` 的 ASCII 限制。"""
    store = _store(tmp_path, "adbkeyboard")
    await store.input_text("美国总统")

    argv = next(item for item in _argv_log(tmp_path) if item[2:4] == ["shell", "am"])
    assert argv[2:] == [
        "shell",
        "am",
        "broadcast",
        "-a",
        "ADB_INPUT_B64",
        "--es",
        "msg",
        base64.b64encode("美国总统".encode()).decode("ascii"),
    ]
    # 两条路只走一条：走了广播就不该再发 `input text`。
    assert not [
        item for item in _argv_log(tmp_path) if item[2:5] == ["shell", "input", "text"]
    ]


async def test_clear_text_broadcasts_the_ime_action(tmp_path: Path) -> None:
    store = _store(tmp_path, "adbkeyboard")
    await store.clear_text()

    argv = next(item for item in _argv_log(tmp_path) if item[2:4] == ["shell", "am"])
    assert argv[2:] == ["shell", "am", "broadcast", "-a", "ADB_CLEAR_TEXT"]


async def test_clear_text_refuses_without_a_capable_ime(tmp_path: Path) -> None:
    """没有 ADB Keyboard 就没有可靠办法清空：必须报错，而不是假装清了。"""
    store = _store(tmp_path, "ok")
    with pytest.raises(MobileError) as exc:
        await store.clear_text()

    assert exc.value.status is ActionStatus.FAILED
    assert "ADB Keyboard" in exc.value.message
    assert not [item for item in _argv_log(tmp_path) if item[2:4] == ["shell", "am"]]


async def test_list_packages_parses_and_filters_locally(tmp_path: Path) -> None:
    store = _store(tmp_path, "ok")

    assert await store.list_packages() == [
        "com.android.settings",
        "com.huawei.browser",
        "com.tencent.mm",
    ]
    assert await store.list_packages("BROWSER") == ["com.huawei.browser"]
    assert await store.list_packages("nope") == []

    # query 只在本机过滤：它不能出现在 argv 里，否则设备输出就成了注入面。
    for item in _argv_log(tmp_path):
        assert "BROWSER" not in item and "nope" not in item


# —— 启动 App ——


async def test_launch_app_resolves_activity_then_uses_am_start(tmp_path: Path) -> None:
    store = _store(tmp_path, "launch_ok")
    await store.launch_app("com.android.settings")

    calls = _argv_log(tmp_path)
    assert [
        item for item in calls if item[3:7] == ["cmd", "package", "resolve-activity", "--brief"]
    ], "必须先问系统要这个包的 launcher activity"
    am = [item for item in calls if item[2:4] == ["shell", "am"]]
    assert am and am[0][-2:] == ["-n", "com.android.settings/.Settings"]
    # 已经解析出 activity 就不该再退 monkey。
    assert not [item for item in calls if item[2:4] == ["shell", "monkey"]]


async def test_launch_app_falls_back_to_monkey_when_resolution_fails(tmp_path: Path) -> None:
    store = _store(tmp_path, "launch_monkey")
    await store.launch_app("com.example.app")

    calls = _argv_log(tmp_path)
    monkey = [item for item in calls if item[2:4] == ["shell", "monkey"]]
    assert monkey and monkey[0][5] == "com.example.app"
    assert not [item for item in calls if item[2:4] == ["shell", "am"]]


async def test_launch_app_ignores_resolution_pointing_at_another_package(
    tmp_path: Path,
) -> None:
    """系统把 intent 兜底到别的包时，不能拿那个组件去 am start。"""
    store = _store(tmp_path, "resolve_wrong_package")
    await store.launch_app("com.example.app")

    calls = _argv_log(tmp_path)
    assert not [item for item in calls if item[2:4] == ["shell", "am"]]
    assert [item for item in calls if item[2:4] == ["shell", "monkey"]]


async def test_launch_app_reports_missing_package_although_exit_code_is_zero(
    tmp_path: Path,
) -> None:
    """monkey 在包不存在时退出码可能是 0，只有 stdout 说了实话。"""
    store = _store(tmp_path, "no_package")
    with pytest.raises(MobileError) as exc:
        await store.launch_app("com.example.missing")

    assert exc.value.status is ActionStatus.FAILED
    assert "No activities found" in exc.value.message


async def test_launch_app_treats_am_start_error_text_as_failure(tmp_path: Path) -> None:
    """`am start` 找不到 activity 时退出码是 0，错误只在 stdout——不能只看退出码。"""
    store = _store(tmp_path, "launch_error")
    with pytest.raises(MobileError) as exc:
        await store.launch_app("com.android.settings")

    assert exc.value.status is ActionStatus.FAILED
    assert "does not exist" in exc.value.message


async def test_launch_app_treats_permission_denial_as_failure(tmp_path: Path) -> None:
    store = _store(tmp_path, "launch_denied")
    with pytest.raises(MobileError) as exc:
        await store.launch_app("com.android.settings")

    assert exc.value.status is ActionStatus.FAILED
    assert "Permission Denial" in exc.value.message


async def test_launch_app_rejects_invalid_package_before_touching_the_device(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, "launch_ok")
    with pytest.raises(MobileError) as exc:
        await store.launch_app("com.android.settings; reboot")

    assert exc.value.status is ActionStatus.FAILED
    assert "不合法" in exc.value.message
    # 连 devices 都不该跑：参数不合规时不该先碰设备再报错。
    assert _argv_log(tmp_path) == []


async def test_launch_app_waits_repeatedly_but_never_raises_on_no_effect(
    tmp_path: Path,
) -> None:
    """等满上限仍没切过去时 launch_app 不抛：把"没确认"留给验证层回答。"""
    store = _store(tmp_path, "launch_no_effect", timeout_s=5.0)
    await store.launch_app("com.android.settings")  # 不抛

    dumps = [
        item
        for item in _argv_log(tmp_path)
        if item[2:5] == ["shell", "dumpsys", "window"]
    ]
    # 期间反复问过前台，而不是问一次就下结论。
    assert len(dumps) >= 3


# —— 分辨率口径：当前朝向，而不是 `wm size` 的自然尺寸 ——
#
# 这一组守的是一个真机上量到的矛盾（小米平板 5 横屏）：`wm size` 报 1600x2560，
# 而 `input tap` / `screencap` 都是 2560x1600。以前 device_info 报前者、observe 报后者，
# 模型先读 device_info 就会认定屏幕宽 1600，再看到右半屏的坐标就不敢点了。


async def test_device_info_reports_the_current_orientation_not_the_panel(tmp_path: Path) -> None:
    store = _store(tmp_path, "landscape")
    info = await store.device_info()

    assert (info.width, info.height) == (2560, 1600)
    assert (info.panel_width, info.panel_height) == (1600, 2560)
    assert info.rotation == 1
    assert info.orientation == "横屏"
    assert info.resolution == "2560x1600"


async def test_device_info_and_observe_agree_on_the_resolution(tmp_path: Path) -> None:
    """两个工具必须报同一个数：模型先读 device_info，再按 observe 的坐标去点。"""
    store = _store(tmp_path, "landscape")
    info = await store.device_info()
    snapshot = await store.observe()

    assert snapshot.device.resolution == info.resolution == "2560x1600"
    assert snapshot.device.rotation == 1
    assert snapshot.device.orientation == "横屏"


async def test_observe_follows_a_rotation_change_within_the_cache_ttl(tmp_path: Path) -> None:
    """device_info 缓存 60 秒；期间平板转了方向，observe 要按**这一次 dump** 的旋转角重算。"""
    store = _store(tmp_path, "ok")
    assert (await store.device_info()).resolution == "720x1600"

    store._adb = _fake_adb(tmp_path, "landscape")  # 设备被转成了横屏
    snapshot = await store.observe()

    assert (snapshot.device.width, snapshot.device.height) == (1600, 720)
    assert snapshot.device.rotation == 1
    # 面板自然尺寸不随转屏变。
    assert (snapshot.device.panel_width, snapshot.device.panel_height) == (720, 1600)


@pytest.mark.parametrize("scenario", ["no_display_info", "displays_fail"])
async def test_device_info_falls_back_to_the_panel_size_without_display_info(
    tmp_path: Path, scenario: str
) -> None:
    """`cur=` / `mRotation=` 都没有，或这条命令自己失败：退回 `wm size` 的自然尺寸
    （也就是修复之前的行为），朝向如实说不知道，不让 device_info 整个失败。"""
    store = _store(tmp_path / scenario, scenario)
    info = await store.device_info()

    assert (info.width, info.height) == (720, 1600)
    assert info.rotation is None
    assert info.orientation is None


# —— 屏幕状态与锁屏 ——
#
# 输出都是小米平板 5 的真机节选。核心事实：锁屏唤醒后不碰它，第 7~10 秒
# `mWakefulness` 还是 Awake、`Display Power` 还是 ON，但屏幕已经在变暗，
# 这时 uiautomator 只剩 SystemUI 的两个遮罩节点。只看 wakefulness 会把它当成亮屏。


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("ok", "on"),
        ("screen_dim", "dim"),
        ("screen_off", "off"),
        ("screen_doze", "dozing"),
        ("screen_dream", "dreaming"),
        ("screen_garbage", "unknown"),
    ],
)
async def test_observe_reports_the_screen_state_from_the_power_manager(
    tmp_path: Path, scenario: str, expected: str
) -> None:
    store = _store(tmp_path / scenario, scenario)
    snapshot = await store.observe()

    assert snapshot.screen == expected


async def test_observe_reports_keyguard_from_the_window_policy(tmp_path: Path) -> None:
    store = _store(tmp_path, "keyguard")
    snapshot = await store.observe()

    assert snapshot.keyguard is True
    assert snapshot.screen == "on"
    assert snapshot.unseen == "锁屏显示中"


@pytest.mark.parametrize(
    ("scenario", "screen", "keyguard"),
    [
        ("power_fail", "unknown", False),  # 电源状态读不到 → 没问到，不冒充亮屏
        ("policy_fail", "on", None),  # 锁屏读不到 → 不知道，不拒绝动作
        ("no_keyguard_field", "on", None),  # ROM 不打印这个字段
    ],
)
async def test_a_failed_screen_read_never_fails_the_observation(
    tmp_path: Path, scenario: str, screen: str, keyguard: bool | None
) -> None:
    store = _store(tmp_path / scenario, scenario)
    snapshot = await store.observe()

    assert snapshot.screen == screen
    assert snapshot.keyguard is keyguard
    # "没问到"不等于"看不见"：没有证据说看不见，就不能拒绝动作。
    assert snapshot.unseen is None


# —— uiautomator 的瞬时失败 ——
#
# 真机上撞到（小米笔记的 WebView 编辑器）：同一屏连着两次 dump 以退出码 1 失败，
# 几分钟后同样的屏连续成功。不重试的后果实测到了——中文已经输进输入框，
# 而紧接着的 after 观察撞上这个失败，整次调用被报成"输入失败"，模型会重发。


async def test_a_transient_dump_failure_is_retried(tmp_path: Path) -> None:
    store = _store(tmp_path, "dump_flaky")
    snapshot = await store.observe()

    assert snapshot.total_nodes == 4
    dumps = [item for item in _argv_log(tmp_path) if item[2:4] == ["shell", "uiautomator"]]
    assert len(dumps) == 2


async def test_persistent_dump_failures_are_bounded_and_actionable(tmp_path: Path) -> None:
    store = _store(tmp_path, "dump_always_fails")
    with pytest.raises(MobileError) as exc:
        await store.observe()

    assert exc.value.status is ActionStatus.FAILED
    assert "连续 3 次" in exc.value.message
    assert "mobile_observe" in exc.value.message
    dumps = [item for item in _argv_log(tmp_path) if item[2:4] == ["shell", "uiautomator"]]
    assert len(dumps) == 3


# ------------------------------------------------------------------ auto serial


async def test_auto_serial_picks_the_only_device(tmp_path: Path) -> None:
    store = _store(tmp_path, "device", serial="auto")
    await store._probe()

    assert store.serial == "AUTO999"
    assert store._auto_resolved is True
    calls = _argv_log(tmp_path)
    # 发现阶段带的是 `-s auto`（adb 的 devices 子命令忽略它）；
    # 之后所有调用必须换成真实 serial，不能再带着 auto 到处跑。
    assert any(item[:2] == ["-s", "auto"] for item in calls)
    assert calls[-1] == ["-s", "AUTO999", "devices", "-l"]


async def test_auto_serial_is_resolved_once_under_concurrency(tmp_path: Path) -> None:
    store = _store(tmp_path, "device", serial="auto")
    await asyncio.gather(store._probe(), store._probe(), store._probe())

    discovery = [item for item in _argv_log(tmp_path) if item[:2] == ["-s", "auto"]]
    assert len(discovery) == 1
    assert store.serial == "AUTO999"


async def test_auto_serial_refuses_multiple_devices(tmp_path: Path) -> None:
    """多台时宁可拒绝，也不替用户挑一台——这是 auto 的硬边界。"""
    store = _store(tmp_path / "multi", "multi", serial="auto")
    with pytest.raises(MobileError) as exc:
        await store._probe()

    assert exc.value.status is ActionStatus.FAILED
    assert "多台" in exc.value.message
    assert "OTHER999" in exc.value.message
    assert store.serial == "auto"  # 解析失败不能悄悄固定成某个设备


async def test_auto_serial_reports_no_device(tmp_path: Path) -> None:
    store = _store(tmp_path / "absent", "absent", serial="auto")
    with pytest.raises(MobileError) as exc:
        await store._probe()

    assert exc.value.status is ActionStatus.UNREACHABLE
    assert "auto 模式" in exc.value.message


async def test_empty_serial_still_fails_fast(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        _store(tmp_path, "device", serial="")


async def test_auto_serial_applies_to_paths_that_skip_probe(tmp_path: Path) -> None:
    """list_packages 走 _text -> _run，**不经过 _probe**，仍必须拿到真实 serial。

    否则会把字面量 auto 传给 shell，报 device 'auto' not found。
    """
    store = _store(tmp_path, "device", serial="auto")
    packages = await store.list_packages()

    assert "com.android.settings" in packages
    assert store.serial == "AUTO999"
    shell_calls = [item for item in _argv_log(tmp_path) if "shell" in item]
    assert shell_calls
    assert all(item[:2] == ["-s", "AUTO999"] for item in shell_calls)
    assert not any(item[:2] == ["-s", "auto"] and "shell" in item for item in _argv_log(tmp_path))
