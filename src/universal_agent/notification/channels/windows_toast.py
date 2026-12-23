"""Windows 系统通知渠道：把统一通知以系统 Toast 弹出（应用内轻提示之外的触达）。

为什么需要它：`inapp` 渠道只是把通知回投到事件总线——页面开着才看得到，窗口最小化、
被别的窗口挡住或用户不在电脑前时，提醒等于没提醒。这里复用既有 `DesktopChannel`
契约注册为 `desktop` 渠道，由它在 Windows 上调用系统 Toast（带系统提示音），再由
Python 侧补一声 `winsound.MessageBeep` 兜底提示音。

边界与诚实口径：

- 只在 Windows 上注册；非 Windows 或显式关闭时 `build_desktop_channel()` 返回 None，
  不注册、不假装有桌面通知。
- 是否启用由调用方传 `enabled`（后端入口用 `desktop_notify_enabled()` 读
  `UA_OS_NOTIFY`，默认开、`0/false/off/no` 关）。测试/嵌入式 `create_app()` 默认关，
  避免测试跑出真实弹窗。
- 投递结果只报 `accepted=True, confirmed=False`：系统 Toast API 调用成功不等于用户
  看见了它，不谎称"已送达确认"。
- 标题/正文经环境变量传给 PowerShell（不进命令行、不做字符串拼接），脚本本体纯
  ASCII 经 stdin 传入，规避中文编码与引号注入问题。
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from collections.abc import Mapping
from typing import Any

from universal_agent.notification.channels.devices import DesktopCapability, DesktopChannel
from universal_agent.notification.service import DeliveryOutcome

_LOGGER = logging.getLogger(__name__)

TOAST_TIMEOUT_S = 12.0
_APP_ID = "UniversalAgent"
_DISABLED_VALUES = frozenset({"0", "false", "off", "no"})

# 纯 ASCII 脚本：标题与正文只从环境变量读，脚本本身不拼接任何外部输入。
_TOAST_SCRIPT = (
    "$ErrorActionPreference = 'Stop'\n"
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
    "ContentType = WindowsRuntime] | Out-Null\n"
    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
    "ContentType = WindowsRuntime] | Out-Null\n"
    "$title = [System.Security.SecurityElement]::Escape($env:UA_TOAST_TITLE)\n"
    "$body = [System.Security.SecurityElement]::Escape($env:UA_TOAST_BODY)\n"
    "$xml = '<toast><visual><binding template=\"ToastText02\">' + "
    "'<text id=\"1\">' + $title + '</text>' + "
    "'<text id=\"2\">' + $body + '</text>' + "
    "'</binding></visual><audio silent=\"false\" /></toast>'\n"
    "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
    "$doc.LoadXml($xml)\n"
    "$toast = New-Object Windows.UI.Notifications.ToastNotification $doc\n"
    "$notifier = [Windows.UI.Notifications.ToastNotificationManager, "
    "Windows.UI.Notifications, ContentType = WindowsRuntime]::CreateToastNotifier('UniversalAgent')\n"
    "$notifier.Show($toast)\n"
)


def desktop_notify_enabled(env: Mapping[str, str] | None = None) -> bool:
    """后端入口是否开启系统通知：默认开，`UA_OS_NOTIFY=0/false/off/no` 关闭。"""
    raw = (env if env is not None else os.environ).get("UA_OS_NOTIFY")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in _DISABLED_VALUES


def build_desktop_channel(
    *,
    enabled: bool = True,
    platform: str | None = None,
    show_fn: Any = None,
) -> DesktopChannel | None:
    """按平台与开关构造桌面通知渠道；不满足条件返回 None（不注册）。"""
    plat = platform if platform is not None else sys.platform
    if not enabled or plat != "win32":
        return None
    return DesktopChannel(DesktopCapability(headless=False, show_fn=show_fn or show_windows_toast))


def _beep() -> None:
    """系统提示音兜底：Toast 自带的 audio 在部分未打包场景不响，再补一声。"""
    try:
        import winsound

        # 用 getattr 取 Win32 专属入口：非 Windows 的类型桩里没有这两个属性。
        beep = getattr(winsound, "MessageBeep", None)
        if callable(beep):
            beep(getattr(winsound, "MB_ICONASTERISK", 0))
    except Exception:  # pragma: no cover - 无音频设备/非 Windows 时静默跳过
        _LOGGER.debug("winsound beep unavailable", exc_info=True)


def _is_win32() -> bool:
    """运行时判断平台。

    不写成函数内的 `sys.platform` 直接比较：mypy 会按目标平台把分支剪成永远成立，
    Linux 上就会把后面的实现整段报成 unreachable。
    """
    return sys.platform == "win32"


async def show_windows_toast(
    title: str,
    content: str,
    *,
    timeout_s: float = TOAST_TIMEOUT_S,
) -> DeliveryOutcome:
    """异步弹出一条 Windows 系统 Toast。失败如实返回 accepted=False 与原因。"""
    if not _is_win32():
        return DeliveryOutcome(accepted=False, error="windows toast is only available on win32")
    env = dict(os.environ)
    env["UA_TOAST_TITLE"] = title or _APP_ID
    env["UA_TOAST_BODY"] = content or ""
    creationflags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        proc = await asyncio.create_subprocess_exec(
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-Command",
            "-",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            creationflags=creationflags,
        )
    except OSError as exc:
        return DeliveryOutcome(accepted=False, error=f"toast spawn failed: {exc}")
    try:
        _, stderr = await asyncio.wait_for(
            proc.communicate(_TOAST_SCRIPT.encode("ascii")), timeout=timeout_s
        )
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return DeliveryOutcome(accepted=False, error=f"toast timeout after {timeout_s}s")
    if proc.returncode != 0:
        detail = (stderr or b"").decode("utf-8", errors="replace").strip()[:200]
        return DeliveryOutcome(
            accepted=False, error=f"toast exit {proc.returncode}: {detail or 'no stderr'}"
        )
    _beep()
    return DeliveryOutcome(accepted=True, confirmed=False, detail="windows toast")


__all__ = [
    "TOAST_TIMEOUT_S",
    "build_desktop_channel",
    "desktop_notify_enabled",
    "show_windows_toast",
]
