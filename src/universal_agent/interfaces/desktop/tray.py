"""Windows 系统托盘图标（纯 ctypes，不引入第三方依赖）。

桌面启动时以独立常驻进程运行（`--tray`，由 `desktop.spawn_tray` 拉起），与后端、
主窗口、桌宠三者生命周期解耦：

- 左键单击：打开主窗口（拉起桌面客户端；已有窗口时客户端会自己聚焦旧窗口）；
- 右键菜单：打开 Universal Agent / 退出 Universal Agent（关闭主窗口 + 停后端 + 移除图标）；
- 资源管理器重启（TaskbarCreated 广播）后自动重新添加图标；
- 单实例：同一数据目录只允许一个托盘进程（命名互斥体），重复启动静默退出。

非 Windows 平台不做任何事（返回 2），桌面端也不会在非 Windows 上拉起它。
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any

_log = logging.getLogger("universal_agent.tray")

# Windows 专属 ctypes 成员：非 Windows 的类型库没有这些名字。本模块只在 Windows 上
# 真正运行（入口有平台守卫）；非 Windows 只需可导入，故用 getattr 兜底成 Any。
_WinDLL: Any = getattr(ctypes, "WinDLL", None)
_WINFUNCTYPE: Any = getattr(ctypes, "WINFUNCTYPE", None)
_get_last_error: Any = getattr(ctypes, "get_last_error", None)
_set_last_error: Any = getattr(ctypes, "set_last_error", None)

# 与 subprocess.CREATE_NO_WINDOW 等值；非 Windows 解释器没有该属性。
_CREATE_NO_WINDOW = 0x08000000

ASSETS = Path(__file__).with_name("assets")
ICON_FILE = ASSETS / "app.ico"
MUTEX_PREFIX = "Local\\UniversalAgent-Tray-"
WINDOW_CLASS = "UniversalAgentTrayWindow"
TOOLTIP = "Universal Agent"

MENU_OPEN_ID = 1
MENU_QUIT_ID = 2
MENU_ITEMS: tuple[tuple[int, str], ...] = (
    (MENU_OPEN_ID, "打开 Universal Agent"),
    (MENU_QUIT_ID, "退出 Universal Agent"),
)

# —— Win32 常量 ——
WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
WM_APP = 0x8000
WM_TRAY = WM_APP + 0x21
NIM_ADD = 0x00000000
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
IDI_APPLICATION = 32512
MF_STRING = 0x00000000
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100
SM_CXSMICON = 49
SM_CYSMICON = 50
ERROR_ALREADY_EXISTS = 183
ERROR_CLASS_ALREADY_EXISTS = 1410

LRESULT = ctypes.c_ssize_t
# 非 Windows 上没有 WINFUNCTYPE：结构体字段类型不能是 None，用 CFUNCTYPE 占位
# （该结构体只在 Windows 的 TrayApp.run() 里被创建，占位类型不会被调用）。
WNDPROC: Any = (_WINFUNCTYPE or ctypes.CFUNCTYPE)(
    LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _NOTIFYICONDATAW(ctypes.Structure):
    """完整 V4 布局（含 balloon 字段），cbSize 与系统期望一致。"""

    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


# --------------------------------------------------------------------------- 纯函数（可单测）


def tray_mutex_name(home: Path) -> str:
    """同一数据目录一个托盘实例：不同 home 互不干扰（与客户端/后端锁口径一致）。"""
    digest = hashlib.sha256(str(Path(home).resolve()).encode("utf-8")).hexdigest()[:16]
    return f"{MUTEX_PREFIX}{digest}"


def client_command(
    home: Path, host: str = "127.0.0.1", *, companion: bool | None = None
) -> list[str]:
    """托盘/桌宠「打开」时拉起的桌面客户端命令；打包后复用当前可执行体。

    `companion=False` 显式带 `--no-companion`（开普通对话界面，不进人物舞台）；
    `None` 沿用桌面客户端默认。
    """
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--home", str(home), "--host", host]
    else:
        cmd = [
            sys.executable,
            "-m",
            "universal_agent.interfaces.desktop.desktop",
            "--home",
            str(home),
            "--host",
            host,
        ]
    if companion is False:
        cmd.append("--no-companion")
    return cmd


def open_main_window(
    home: Path, host: str = "127.0.0.1", *, companion: bool | None = None
) -> int:
    """拉起桌面客户端进程（已有窗口时客户端自己聚焦旧窗口）。返回 pid。"""
    cmd = client_command(home, host, companion=companion)
    log_path = Path(home) / "logs" / "tray-open.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as out:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            close_fds=True,
            creationflags=_CREATE_NO_WINDOW,
        )
    _log.info("托盘：已拉起桌面客户端 pid=%s", proc.pid)
    return proc.pid


def stop_backend_for(home: Path, host: str = "127.0.0.1") -> bool:
    """请求后端正常停止并等待退出；没在运行或未受理都返回 False（不抛）。"""
    try:
        from universal_agent.interfaces.api.server import (
            request_backend_stop,
            wait_backend_stopped,
        )
    except Exception:  # pragma: no cover - 依赖缺失时不要拖垮退出流程
        _log.exception("托盘：导入后端控制函数失败")
        return False
    data_dir = Path(os.environ.get("UA_DATA_DIR", str(Path(home) / "data")))
    try:
        ok, detail = request_backend_stop(data_dir, host)
        if not ok:
            _log.info("托盘：后端未受理停止请求（%s）", detail)
            return False
        return wait_backend_stopped(data_dir, host)
    except Exception:
        _log.exception("托盘：停止后端失败")
        return False


def close_main_windows() -> int:
    """向所有标题为 WINDOW_TITLE 的可见顶层窗口发送 WM_CLOSE，返回关闭数。"""
    if sys.platform == "win32":
        from universal_agent.interfaces.desktop.desktop import (
            WINDOW_TITLE,
            find_windows_by_title,
        )

        handles = find_windows_by_title(WINDOW_TITLE)
        if not handles:
            return 0
        user32 = _WinDLL("user32", use_last_error=True)
        user32.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.PostMessageW.restype = wintypes.BOOL
        for hwnd in handles:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        return len(handles)
    else:
        return 0


def stop_pet(home: Path) -> bool:
    """结束随应用拉起的桌宠进程（含它拉起的 Live2D 辅助进程）。没在运行返回 False。"""
    pid_file = Path(home) / "pet.pid"
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        _log.exception("托盘：结束桌宠失败")
        return False
    with contextlib.suppress(OSError):
        pid_file.unlink()
    return True


def quit_application(home: Path, host: str = "127.0.0.1") -> None:
    """托盘「退出」：先关主窗口（客户端随之退出），再退桌宠，最后停后端。"""
    closed = close_main_windows()
    pet = stop_pet(Path(home))
    stopped = stop_backend_for(Path(home), host)
    _log.info("托盘：退出应用 closed=%s pet=%s stopped=%s", closed, pet, stopped)


def _acquire_single_instance(home: Path) -> bool:
    """同一数据目录只允许一个托盘进程；已存在返回 False。"""
    global _TRAY_MUTEX_HANDLE
    if sys.platform == "win32":
        kernel32 = _WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        name = tray_mutex_name(home)
        _set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            return True
        if _get_last_error() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        if _TRAY_MUTEX_HANDLE is not None:
            kernel32.CloseHandle(_TRAY_MUTEX_HANDLE)
        _TRAY_MUTEX_HANDLE = handle
        return True
    else:
        return True


_TRAY_MUTEX_HANDLE: Any = None  # 进程退出时由系统释放


# --------------------------------------------------------------------------- 托盘窗口


class TrayApp:
    """隐藏顶层窗口 + Shell_NotifyIcon 托盘图标 + 消息循环。仅 Windows。"""

    def __init__(
        self,
        home: Path,
        host: str = "127.0.0.1",
        *,
        on_open: Callable[[], object] | None = None,
        on_quit: Callable[[], object] | None = None,
    ) -> None:
        self.home = Path(home)
        self.host = host
        self._on_open = on_open or (lambda: open_main_window(self.home, self.host))
        self._on_quit = on_quit or (lambda: quit_application(self.home, self.host))
        self._hwnd: Any = None
        self._hicon: Any = None
        self._taskbar_created = 0
        self._proc_ref: object = None
        self._user32: Any = None
        self._kernel32: Any = None
        self._shell32: Any = None

    # —— Win32 API 声明 ——
    def _register_api(self) -> None:
        u = _WinDLL("user32", use_last_error=True)
        k = _WinDLL("kernel32", use_last_error=True)
        sh = _WinDLL("shell32", use_last_error=True)
        u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.DefWindowProcW.restype = LRESULT
        u.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        u.GetMessageW.restype = ctypes.c_int
        u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
        u.RegisterClassExW.restype = ctypes.c_ushort
        u.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        u.CreateWindowExW.restype = wintypes.HWND
        u.DestroyWindow.argtypes = [wintypes.HWND]
        u.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        u.RegisterWindowMessageW.restype = wintypes.UINT
        sh.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
        sh.Shell_NotifyIconW.restype = wintypes.BOOL
        u.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        u.LoadImageW.restype = wintypes.HANDLE
        u.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPVOID]
        u.LoadIconW.restype = wintypes.HICON
        u.GetSystemMetrics.argtypes = [ctypes.c_int]
        u.GetSystemMetrics.restype = ctypes.c_int
        u.CreatePopupMenu.argtypes = []
        u.CreatePopupMenu.restype = wintypes.HMENU
        u.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
        u.TrackPopupMenu.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.LPVOID,
        ]
        u.TrackPopupMenu.restype = ctypes.c_int
        u.DestroyMenu.argtypes = [wintypes.HMENU]
        u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.PostMessageW.restype = wintypes.BOOL
        u.PostQuitMessage.argtypes = [ctypes.c_int]
        u.SetProcessDPIAware.argtypes = []
        k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k.GetModuleHandleW.restype = wintypes.HANDLE
        self._user32 = u
        self._kernel32 = k
        self._shell32 = sh

    def _load_icon(self) -> Any:
        u = self._user32
        cx = u.GetSystemMetrics(SM_CXSMICON) or 16
        cy = u.GetSystemMetrics(SM_CYSMICON) or 16
        hicon = u.LoadImageW(None, str(ICON_FILE), IMAGE_ICON, cx, cy, LR_LOADFROMFILE)
        if not hicon:
            _log.warning(
                "托盘：加载 %s 失败（winerror=%s），退回系统默认图标",
                ICON_FILE,
                _get_last_error(),
            )
            hicon = u.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))
        return hicon

    def _notify_data(self) -> _NOTIFYICONDATAW:
        data = _NOTIFYICONDATAW()
        data.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        data.hWnd = self._hwnd
        data.uID = 1
        data.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        data.uCallbackMessage = WM_TRAY
        data.hIcon = self._hicon
        data.szTip = TOOLTIP
        return data

    def _add_icon(self) -> bool:
        if not self._hicon:
            self._hicon = self._load_icon()
        data = self._notify_data()
        ok = bool(self._shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(data)))
        if ok:
            _log.info("托盘图标已添加")
        return ok

    def _delete_icon(self) -> None:
        if self._user32 is None or self._hwnd is None:
            return
        data = self._notify_data()
        self._shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(data))

    def _safe(self, fn: Callable[[], object]) -> None:
        try:
            fn()
        except Exception:
            _log.exception("托盘：菜单动作执行失败")

    def _show_menu(self, hwnd: Any) -> None:
        u = self._user32
        menu = u.CreatePopupMenu()
        if not menu:
            return
        cmd = 0
        try:
            for item_id, label in MENU_ITEMS:
                u.AppendMenuW(menu, MF_STRING, item_id, label)
            pt = wintypes.POINT()
            u.GetCursorPos(ctypes.byref(pt))
            # KB 规范：弹出前把宿主窗口设前台，菜单结束后补一条空消息，否则点空白处菜单不消失。
            u.SetForegroundWindow(hwnd)
            cmd = u.TrackPopupMenu(
                menu,
                TPM_RIGHTBUTTON | TPM_RETURNCMD,
                pt.x,
                pt.y,
                0,
                hwnd,
                None,
            )
            u.PostMessageW(hwnd, WM_NULL, 0, 0)
        finally:
            u.DestroyMenu(menu)
        if cmd == MENU_OPEN_ID:
            self._safe(self._on_open)
        elif cmd == MENU_QUIT_ID:
            self._safe(self._on_quit)
            u.PostMessageW(hwnd, WM_CLOSE, 0, 0)

    def _wndproc(self, hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
        try:
            if msg == WM_TRAY:
                event = lparam & 0xFFFF
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self._safe(self._on_open)
                elif event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._show_menu(hwnd)
                return 0
            if self._taskbar_created and msg == self._taskbar_created:
                self._add_icon()
                return 0
            if msg == WM_DESTROY:
                self._user32.PostQuitMessage(0)
                return 0
        except Exception:
            _log.exception("托盘窗口消息处理异常 msg=%s", msg)
        proc_result: int = self._user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        return proc_result

    def run(self) -> int:
        if sys.platform == "win32":
            self._register_api()
            u, k = self._user32, self._kernel32
            try:
                u.SetProcessDPIAware()
            except Exception:  # pragma: no cover
                pass
            hinst = k.GetModuleHandleW(None)
            self._proc_ref = WNDPROC(self._wndproc)
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.lpfnWndProc = self._proc_ref
            wc.hInstance = hinst
            wc.lpszClassName = WINDOW_CLASS
            if not u.RegisterClassExW(ctypes.byref(wc)):
                err = _get_last_error()
                if err != ERROR_CLASS_ALREADY_EXISTS:
                    _log.error("托盘：RegisterClassExW 失败 winerror=%s", err)
                    return 1
            # 普通隐藏顶层窗口而不是 message-only：message-only 窗口收不到 TaskbarCreated 广播。
            hwnd = u.CreateWindowExW(
                0, WINDOW_CLASS, TOOLTIP, 0, 0, 0, 0, 0, None, None, hinst, None
            )
            if not hwnd:
                _log.error("托盘：CreateWindowExW 失败 winerror=%s", _get_last_error())
                return 1
            self._hwnd = hwnd
            self._taskbar_created = u.RegisterWindowMessageW("TaskbarCreated")
            if not self._add_icon():
                _log.error("托盘：Shell_NotifyIconW 添加图标失败 winerror=%s", _get_last_error())
                u.DestroyWindow(hwnd)
                return 1
            msg = wintypes.MSG()
            try:
                while True:
                    ret = u.GetMessageW(ctypes.byref(msg), None, 0, 0)
                    if ret <= 0:  # 0 = WM_QUIT；-1 = 错误
                        break
                    u.TranslateMessage(ctypes.byref(msg))
                    u.DispatchMessageW(ctypes.byref(msg))
            finally:
                self._delete_icon()
            return 0
        else:
            _log.error("托盘只在 Windows 上可用")
            return 2


# --------------------------------------------------------------------------- 进程入口


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="universal-agent-tray")
    parser.add_argument("--home", help="覆盖 UA_HOME（数据目录根）")
    parser.add_argument("--host", default="127.0.0.1", help="后端监听地址（默认 127.0.0.1）")
    return parser


def _configure_logging(home: Path) -> None:
    log_dir = home / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(log_dir / "tray.log"),
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if sys.platform == "win32":
        if args.home:
            os.environ["UA_HOME"] = args.home
        from universal_agent.interfaces.api.server import app_home

        home = app_home()
        _configure_logging(home)
        if not _acquire_single_instance(home):
            _log.info("托盘已在运行，本次退出（home=%s）", home)
            return 0
        _log.info("托盘进程启动 home=%s host=%s pid=%s", home, args.host, os.getpid())
        return TrayApp(home, args.host).run()
    else:
        print("托盘图标只在 Windows 上可用", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
