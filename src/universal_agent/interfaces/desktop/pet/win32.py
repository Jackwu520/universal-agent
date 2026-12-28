"""Win32 覆盖层与输入条窗口（ctypes 直调，无第三方依赖）。

两条窗口，各有分工：

- `PetOverlayWindow`：全屏分层透明窗口（`UpdateLayeredWindow` + 32bpp DIB），
  `WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`。
  `WM_NCHITTEST` 查帧像素 alpha：透明处返回 `HTTRANSPARENT` 让鼠标穿透到桌面，
  不透明处才是窗口——桌宠"浮在桌面上"而不挡住桌面。不抢焦点、不进任务栏/Alt+Tab。
- `InputBar`：`Alt+空格` 呼出的无边框小窗，内嵌真正的 Win32 `EDIT` 控件拿到键盘
  焦点（分层窗口不能激活，无法直接收字）。Enter 提交、Esc 取消、失焦自动收起。

所有 Win32 调用都收在 `_Win` 里、类型标成 `Any`（与 `world/desktop/controller.py`
同一写法）：本模块只在 Windows 上被 `app.py` 导入，但 mypy 在非 Windows 上仍会
静态检查整个包。
"""

from __future__ import annotations

import contextlib
import ctypes
import time
from collections.abc import Callable
from typing import Any

# —— Win32 常量 ——
WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000
WS_CHILD = 0x40000000
ES_AUTOHSCROLL = 0x0080
WS_EX_LAYERED = 0x00080000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
CS_VREDRAW = 0x0001
CS_HREDRAW = 0x0002
CS_DBLCLKS = 0x0008
ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
SW_HIDE = 0
SW_SHOW = 5
SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
WM_DESTROY = 0x0002
WM_ACTIVATE = 0x0006
WM_KEYDOWN = 0x0100
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MOUSEACTIVATE = 0x0021
WM_NCHITTEST = 0x0084
WM_HOTKEY = 0x0312
WM_CTLCOLOREDIT = 0x0133
WM_SETTEXT = 0x000C
WM_GETTEXT = 0x000D
WM_GETTEXTLENGTH = 0x000E
WM_SETFONT = 0x0030
WM_KEYUP = 0x0101
HTTRANSPARENT = -1
HTCLIENT = 1
MA_NOACTIVATE = 3
VK_RETURN = 0x0D
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
MOD_ALT = 0x0001
GWLP_WNDPROC = -4
EM_SETCUEBANNER = 0x1501
GWL_STYLE = -16
SS_CENTER = 0x0001
PM_REMOVE = 0x0001
MONITOR_DEFAULTTONEAREST = 2
MONITOR_DEFAULTTOPRIMARY = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
SM_CXSCREEN = 0
SM_CYSCREEN = 1
DIB_RGB_COLORS = 0
BI_RGB = 0
_CW_USEDEFAULT = -2147483648

# 颜色：COLORREF 是 0x00BBGGRR
_BG_COLOR = 0x002A170F  # #0F172A 深蓝
_FG_COLOR = 0x00F8FAFC  # #F8FAFC
_CUE_COLOR = 0x0094A3B8  # #94A3B8 偏亮一些的灰蓝

_EXCLUDED_FULLSCREEN_CLASSES = frozenset(
    {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow"}
)


# —— 结构体（cpp 布局一致；不用 ctypes.wintypes 以保持跨平台可导入）——


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", ctypes.c_ulong),
        ("pt", _POINT),
    ]


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("style", ctypes.c_uint),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.c_void_p),
        ("hIcon", ctypes.c_void_p),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
        ("hIconSm", ctypes.c_void_p),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", ctypes.c_ushort),
        ("biBitCount", ctypes.c_ushort),
        ("biCompression", ctypes.c_uint),
        ("biSizeImage", ctypes.c_uint),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", ctypes.c_uint),
        ("biClrImportant", ctypes.c_uint),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_uint),
    ]


def _signed_x(lparam: int) -> int:
    return ctypes.c_short(lparam & 0xFFFF).value


def _signed_y(lparam: int) -> int:
    return ctypes.c_short((lparam >> 16) & 0xFFFF).value


class _Win:
    """Win32 函数表（懒加载，只在 Windows 上被构造）。"""

    def __init__(self) -> None:
        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:  # pragma: no cover - 非 Windows 不会走到
            raise OSError("Win32 仅 Windows 可用")
        self.user32: Any = win_dll("user32", use_last_error=True)
        self.gdi32: Any = win_dll("gdi32", use_last_error=True)
        self.kernel32: Any = win_dll("kernel32", use_last_error=True)
        self._wndproc_type: Any = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
            ctypes.c_ssize_t,
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        )
        self._setup()

    def _setup(self) -> None:
        u, g, k = self.user32, self.gdi32, self.kernel32
        u.GetSystemMetrics.argtypes = [ctypes.c_int]
        u.GetSystemMetrics.restype = ctypes.c_int
        u.RegisterClassExW.argtypes = [ctypes.c_void_p]
        u.RegisterClassExW.restype = ctypes.c_ushort
        u.CreateWindowExW.argtypes = [
            ctypes.c_uint,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        u.CreateWindowExW.restype = ctypes.c_void_p
        u.DefWindowProcW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        u.DefWindowProcW.restype = ctypes.c_ssize_t
        u.DestroyWindow.argtypes = [ctypes.c_void_p]
        u.DestroyWindow.restype = ctypes.c_int
        u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.ShowWindow.restype = ctypes.c_int
        u.SetWindowPos.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        u.SetWindowPos.restype = ctypes.c_int
        u.UpdateLayeredWindow.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(_POINT),
            ctypes.POINTER(_SIZE),
            ctypes.c_void_p,
            ctypes.POINTER(_POINT),
            ctypes.c_uint,
            ctypes.POINTER(_BLENDFUNCTION),
            ctypes.c_uint,
        ]
        u.UpdateLayeredWindow.restype = ctypes.c_int
        u.GetDC.argtypes = [ctypes.c_void_p]
        u.GetDC.restype = ctypes.c_void_p
        u.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        u.ReleaseDC.restype = ctypes.c_int
        u.PeekMessageW.argtypes = [
            ctypes.POINTER(_MSG),
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
        ]
        u.PeekMessageW.restype = ctypes.c_int
        u.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
        u.TranslateMessage.restype = ctypes.c_int
        u.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
        u.DispatchMessageW.restype = ctypes.c_ssize_t
        u.PostQuitMessage.argtypes = [ctypes.c_int]
        u.PostQuitMessage.restype = None
        u.RegisterHotKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
        u.RegisterHotKey.restype = ctypes.c_int
        u.UnregisterHotKey.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.UnregisterHotKey.restype = ctypes.c_int
        u.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u.GetAsyncKeyState.restype = ctypes.c_short
        u.GetForegroundWindow.argtypes = []
        u.GetForegroundWindow.restype = ctypes.c_void_p
        u.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
        u.GetWindowRect.restype = ctypes.c_int
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        u.GetWindowThreadProcessId.restype = ctypes.c_ulong
        u.IsWindowVisible.argtypes = [ctypes.c_void_p]
        u.IsWindowVisible.restype = ctypes.c_int
        u.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        u.GetCursorPos.restype = ctypes.c_int
        u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        u.SetForegroundWindow.restype = ctypes.c_int
        u.SetFocus.argtypes = [ctypes.c_void_p]
        u.SetFocus.restype = ctypes.c_void_p
        u.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        u.LoadCursorW.restype = ctypes.c_void_p
        u.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        u.GetClassNameW.restype = ctypes.c_int
        u.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
        u.GetWindowTextLengthW.restype = ctypes.c_int
        u.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        u.GetWindowTextW.restype = ctypes.c_int
        u.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        u.SendMessageW.restype = ctypes.c_ssize_t
        u.CallWindowProcW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        u.CallWindowProcW.restype = ctypes.c_ssize_t
        u.MonitorFromWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        u.MonitorFromWindow.restype = ctypes.c_void_p
        u.MonitorFromPoint.argtypes = [_POINT, ctypes.c_uint]
        u.MonitorFromPoint.restype = ctypes.c_void_p
        u.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
        u.GetMonitorInfoW.restype = ctypes.c_int
        long_ptr = getattr(u, "SetWindowLongPtrW", None) or u.SetWindowLongW
        long_ptr.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        long_ptr.restype = ctypes.c_ssize_t
        self.set_window_long = long_ptr
        g.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        g.CreateCompatibleDC.restype = ctypes.c_void_p
        g.CreateDIBSection.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_BITMAPINFOHEADER),
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        g.CreateDIBSection.restype = ctypes.c_void_p
        g.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        g.SelectObject.restype = ctypes.c_void_p
        g.DeleteObject.argtypes = [ctypes.c_void_p]
        g.DeleteObject.restype = ctypes.c_int
        g.DeleteDC.argtypes = [ctypes.c_void_p]
        g.DeleteDC.restype = ctypes.c_int
        g.SetTextColor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        g.SetTextColor.restype = ctypes.c_uint
        g.SetBkColor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        g.SetBkColor.restype = ctypes.c_uint
        g.CreateSolidBrush.argtypes = [ctypes.c_uint]
        g.CreateSolidBrush.restype = ctypes.c_void_p
        g.CreateFontW.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_wchar_p,
        ]
        g.CreateFontW.restype = ctypes.c_void_p
        k.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        k.GetModuleHandleW.restype = ctypes.c_void_p
        k.GetCurrentProcessId.argtypes = []
        k.GetCurrentProcessId.restype = ctypes.c_ulong
        with contextlib.suppress(Exception):
            u.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            u.SetProcessDpiAwarenessContext.restype = ctypes.c_int
            u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))


_win_state: _Win | None = None


def _win() -> _Win:
    global _win_state
    if _win_state is None:
        _win_state = _Win()
    return _win_state


def dpi_aware() -> None:
    """尽早把进程设为 per-monitor v2 DPI 感知（坐标与物理像素一致）。"""
    with contextlib.suppress(Exception):
        _win()


# —— 显示器与全屏判定 ——


def virtual_screen_rect() -> tuple[int, int, int, int]:
    """虚拟屏幕（所有显示器并集）的 (left, top, width, height)，物理像素。"""
    u = _win().user32
    left = int(u.GetSystemMetrics(SM_XVIRTUALSCREEN))
    top = int(u.GetSystemMetrics(SM_YVIRTUALSCREEN))
    width = int(u.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    height = int(u.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    if width <= 0 or height <= 0:
        width = int(u.GetSystemMetrics(SM_CXSCREEN))
        height = int(u.GetSystemMetrics(SM_CYSCREEN))
        left, top = 0, 0
    return left, top, width, height


def primary_monitor_rect() -> tuple[int, int, int, int]:
    """主显示器的 (left, top, width, height)，物理像素。

    多屏时虚拟桌面可能是 `(-1920, 0, 3840, 1082)`：输入条、进度条这类"居中"的
    元素要以主屏为锚点，否则会骑在两块屏的接缝上。主屏左上角恒为 (0, 0)，
    所以从 (0, 0) 取最近显示器就是主屏。
    """
    w = _win()
    u = w.user32
    monitor = int(u.MonitorFromPoint(_POINT(0, 0), MONITOR_DEFAULTTOPRIMARY) or 0)
    if monitor:
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if u.GetMonitorInfoW(ctypes.c_void_p(monitor), ctypes.byref(info)):
            mon = info.rcMonitor
            width = int(mon.right - mon.left)
            height = int(mon.bottom - mon.top)
            if width > 0 and height > 0:
                return int(mon.left), int(mon.top), width, height
    left, top, width, height = virtual_screen_rect()
    return left, top, width, height


def cursor_pos() -> tuple[int, int]:
    point = _POINT()
    _win().user32.GetCursorPos(ctypes.byref(point))
    return int(point.x), int(point.y)


def own_process_id() -> int:
    return int(_win().kernel32.GetCurrentProcessId())


def esc_key_down() -> bool:
    return bool(int(_win().user32.GetAsyncKeyState(VK_ESCAPE)) & 0x8000)


def _class_name(hwnd: int) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    _win().user32.GetClassNameW(ctypes.c_void_p(hwnd), buffer, 256)
    return buffer.value


def foreground_fullscreen(*, own_pid: int | None = None) -> bool:
    """前台窗口是否正盖满它所在的显示器（全屏视频/幻灯片/游戏）——是则桌宠应让位。

    排除桌面壳层窗口（Progman/WorkerW/任务栏）与自己的进程：桌面/开始菜单
    本身铺满屏幕，但那不是"全屏应用"。
    """
    w = _win()
    u = w.user32
    hwnd = int(u.GetForegroundWindow() or 0)
    if not hwnd:
        return False
    if not u.IsWindowVisible(ctypes.c_void_p(hwnd)):
        return False
    pid = ctypes.c_ulong(0)
    u.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
    if own_pid is not None and int(pid.value) == own_pid:
        return False
    if _class_name(hwnd) in _EXCLUDED_FULLSCREEN_CLASSES:
        return False
    rect = _RECT()
    if not u.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
        return False
    monitor = int(u.MonitorFromWindow(ctypes.c_void_p(hwnd), MONITOR_DEFAULTTONEAREST) or 0)
    if not monitor:
        return False
    info = _MONITORINFO()
    info.cbSize = ctypes.sizeof(_MONITORINFO)
    if not u.GetMonitorInfoW(ctypes.c_void_p(monitor), ctypes.byref(info)):
        return False
    mon = info.rcMonitor
    tolerance = 2
    covers = (
        rect.left <= mon.left + tolerance
        and rect.top <= mon.top + tolerance
        and rect.right >= mon.right - tolerance
        and rect.bottom >= mon.bottom - tolerance
    )
    return bool(covers and (rect.right - rect.left) >= 640)


# —— 覆盖层窗口 ——

_overlay_proc_ref: Any = None
_win_instance: Any = None
_overlay_windows: dict[int, PetOverlayWindow] = {}


def _overlay_proc(hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
    window = _overlay_windows.get(int(hwnd or 0))
    if window is not None:
        handled = window._handle_message(int(msg), int(wparam), int(lparam))
        if handled is not None:
            return handled
    return int(_win().user32.DefWindowProcW(hwnd, msg, wparam, lparam))


def _ensure_overlay_class() -> None:
    global _overlay_proc_ref, _win_instance
    if _overlay_proc_ref is not None:
        return
    w = _win()
    _overlay_proc_ref = w._wndproc_type(_overlay_proc)
    hinst = w.kernel32.GetModuleHandleW(None)
    _win_instance = hinst
    cls = _WNDCLASSEXW()
    cls.cbSize = ctypes.sizeof(_WNDCLASSEXW)
    cls.style = CS_VREDRAW | CS_HREDRAW | CS_DBLCLKS
    cls.lpfnWndProc = ctypes.cast(_overlay_proc_ref, ctypes.c_void_p).value
    cls.hInstance = hinst
    cls.hCursor = w.user32.LoadCursorW(None, ctypes.c_void_p(32512))
    cls.lpszClassName = "UACompanionOverlay"
    if not w.user32.RegisterClassExW(ctypes.byref(cls)):
        # 已注册过（同一进程里第二次构造覆盖层）不算失败
        pass


class PetOverlayWindow:
    """全屏分层透明覆盖层。鼠标事件与热键通过回调送出，坐标是绝对屏幕坐标。"""

    def __init__(
        self,
        *,
        bounds: tuple[int, int, int, int],
        on_hit_test: Callable[[int, int], bool],
        on_mouse: Callable[[str, int, int], None],
        on_hotkey: Callable[[], None],
    ) -> None:
        _ensure_overlay_class()
        w = _win()
        self._w = w
        self.bounds = bounds
        self._on_hit_test = on_hit_test
        self._on_mouse = on_mouse
        self._on_hotkey = on_hotkey
        left, top, width, height = bounds
        self._left, self._top = left, top
        self._width, self._height = width, height
        exstyle = WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        hwnd = int(
            w.user32.CreateWindowExW(
                exstyle,
                "UACompanionOverlay",
                "UA Companion",
                WS_POPUP,
                left,
                top,
                width,
                height,
                None,
                None,
                _win_instance,
                None,
            )
            or 0
        )
        if not hwnd:
            raise OSError("创建桌宠覆盖层窗口失败")
        self.hwnd = hwnd
        _overlay_windows[hwnd] = self
        # DIB：32bpp top-down（biHeight 为负）
        self._hdc_screen = int(w.user32.GetDC(None))
        self._hdc_mem = int(w.gdi32.CreateCompatibleDC(ctypes.c_void_p(self._hdc_screen)))
        self._bmi = _BITMAPINFOHEADER()
        self._bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        self._bmi.biWidth = width
        self._bmi.biHeight = -height
        self._bmi.biPlanes = 1
        self._bmi.biBitCount = 32
        self._bmi.biCompression = BI_RGB
        self._bits = ctypes.c_void_p()
        hbmp = int(
            w.gdi32.CreateDIBSection(
                ctypes.c_void_p(self._hdc_mem),
                ctypes.byref(self._bmi),
                DIB_RGB_COLORS,
                ctypes.byref(self._bits),
                None,
                0,
            )
            or 0
        )
        if not hbmp or not self._bits.value:
            raise OSError("创建覆盖层位图失败")
        self._hbmp = hbmp
        w.gdi32.SelectObject(ctypes.c_void_p(self._hdc_mem), ctypes.c_void_p(hbmp))
        self._hotkey_ok = bool(
            w.user32.RegisterHotKey(ctypes.c_void_p(hwnd), 1, MOD_ALT, VK_SPACE)
        )
        self.visible = True
        self._push_point_dst = _POINT(left, top)
        self._push_point_src = _POINT(0, 0)
        self._push_size = _SIZE(width, height)
        self._blend = _BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        w.user32.ShowWindow(ctypes.c_void_p(hwnd), SW_SHOWNOACTIVATE)
        w.user32.SetWindowPos(
            ctypes.c_void_p(hwnd),
            ctypes.c_void_p(HWND_TOPMOST),
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
        )

    @property
    def hotkey_registered(self) -> bool:
        return self._hotkey_ok

    def _handle_message(self, msg: int, wparam: int, lparam: int) -> int | None:
        if msg == WM_NCHITTEST:
            x = _signed_x(lparam)
            y = _signed_y(lparam)
            try:
                hit = self._on_hit_test(x, y)
            except Exception:
                hit = False
            return HTCLIENT if hit else HTTRANSPARENT
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg in (WM_LBUTTONDOWN, WM_LBUTTONUP, WM_LBUTTONDBLCLK, WM_RBUTTONDOWN, WM_MOUSEMOVE):
            x = self._left + _signed_x(lparam)
            y = self._top + _signed_y(lparam)
            kind = {
                WM_LBUTTONDOWN: "down",
                WM_LBUTTONUP: "up",
                WM_LBUTTONDBLCLK: "dblclick",
                WM_RBUTTONDOWN: "rclick",
                WM_MOUSEMOVE: "move",
            }[msg]
            try:
                self._on_mouse(kind, x, y)
            except Exception:
                pass
            return 0 if msg != WM_MOUSEMOVE else None
        if msg == WM_HOTKEY:
            if int(wparam) == 1:
                try:
                    self._on_hotkey()
                except Exception:
                    pass
            return 0
        if msg == WM_DESTROY:
            self._w.user32.PostQuitMessage(0)
            return 0
        return None

    def push_frame(self, image: Any) -> bool:
        """把一帧 RGBA(PIL.Image) 推到桌面。返回是否成功。"""
        if not self.visible:
            return False
        raw = image.tobytes("raw", "BGRA")
        if len(raw) != self._width * self._height * 4:
            return False
        bits = self._bits.value
        if not bits:
            return False
        ctypes.memmove(bits, raw, len(raw))
        ok = self._w.user32.UpdateLayeredWindow(
            ctypes.c_void_p(self.hwnd),
            None,
            ctypes.byref(self._push_point_dst),
            ctypes.byref(self._push_size),
            ctypes.c_void_p(self._hdc_mem),
            ctypes.byref(self._push_point_src),
            0,
            ctypes.byref(self._blend),
            ULW_ALPHA,
        )
        return bool(ok)

    def show(self) -> None:
        if self.visible:
            return
        self.visible = True
        self._w.user32.ShowWindow(ctypes.c_void_p(self.hwnd), SW_SHOWNOACTIVATE)

    def hide(self) -> None:
        if not self.visible:
            return
        self.visible = False
        self._w.user32.ShowWindow(ctypes.c_void_p(self.hwnd), SW_HIDE)

    def destroy(self) -> None:
        with contextlib.suppress(Exception):
            self._w.user32.UnregisterHotKey(ctypes.c_void_p(self.hwnd), 1)
        with contextlib.suppress(Exception):
            self._w.user32.DestroyWindow(ctypes.c_void_p(self.hwnd))
        _overlay_windows.pop(self.hwnd, None)
        with contextlib.suppress(Exception):
            self._w.gdi32.DeleteObject(ctypes.c_void_p(self._hbmp))
            self._w.gdi32.DeleteDC(ctypes.c_void_p(self._hdc_mem))
            self._w.user32.ReleaseDC(None, ctypes.c_void_p(self._hdc_screen))


# —— 输入条窗口 ——

_input_proc_ref: Any = None
_edit_proc_ref: Any = None
_input_windows: dict[int, InputBar] = {}
_edit_owner: dict[int, InputBar] = {}
_edit_prev: dict[int, int] = {}
_input_brush: int = 0


def _edit_proc(hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
    owner = _edit_owner.get(int(hwnd or 0))
    if owner is not None:
        if msg == WM_KEYDOWN and int(wparam) in (VK_RETURN, VK_ESCAPE):
            if int(wparam) == VK_RETURN:
                owner._submit()
            else:
                owner._cancel()
            return 0
    prev = _edit_prev.get(int(hwnd or 0), 0)
    if prev:
        return int(_win().user32.CallWindowProcW(ctypes.c_void_p(prev), hwnd, msg, wparam, lparam))
    return int(_win().user32.DefWindowProcW(hwnd, msg, wparam, lparam))


def _input_proc(hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
    owner = _input_windows.get(int(hwnd or 0))
    if owner is not None:
        if msg == WM_CTLCOLOREDIT:
            hdc = wparam
            w = _win()
            w.gdi32.SetTextColor(ctypes.c_void_p(hdc), _FG_COLOR)
            w.gdi32.SetBkColor(ctypes.c_void_p(hdc), _BG_COLOR)
            return _input_brush
        if msg == WM_ACTIVATE and (int(wparam) & 0xFFFF) == 0 and owner.visible:
            owner.hide()
            owner._cancel(keep_hidden=True)
            return 0
        if msg == WM_DESTROY:
            _input_windows.pop(int(hwnd or 0), None)
            return 0
    return int(_win().user32.DefWindowProcW(hwnd, msg, wparam, lparam))


def _ensure_input_class() -> None:
    global _input_proc_ref, _edit_proc_ref, _input_brush
    if _input_proc_ref is not None:
        return
    w = _win()
    _input_proc_ref = w._wndproc_type(_input_proc)
    _edit_proc_ref = w._wndproc_type(_edit_proc)
    _input_brush = int(w.gdi32.CreateSolidBrush(_BG_COLOR))
    hinst = w.kernel32.GetModuleHandleW(None)
    cls = _WNDCLASSEXW()
    cls.cbSize = ctypes.sizeof(_WNDCLASSEXW)
    cls.style = CS_HREDRAW | CS_VREDRAW
    cls.lpfnWndProc = ctypes.cast(_input_proc_ref, ctypes.c_void_p).value
    cls.hInstance = hinst
    cls.hCursor = w.user32.LoadCursorW(None, ctypes.c_void_p(32512))
    cls.hbrBackground = ctypes.c_void_p(_input_brush)
    cls.lpszClassName = "UACompanionInput"
    with contextlib.suppress(Exception):
        w.user32.RegisterClassExW(ctypes.byref(cls))


class InputBar:
    """`Alt+空格` 输入条：无边框置顶小窗 + 原生 EDIT 控件。"""

    HEIGHT = 56

    def __init__(
        self,
        *,
        bounds: tuple[int, int, int, int],
        on_submit: Callable[[str], None],
        on_cancel: Callable[[], None],
    ) -> None:
        _ensure_input_class()
        w = _win()
        self._w = w
        vx, vy, vw, _vh = bounds
        # 以主屏（而不是所有屏拼成的虚拟桌面）为锚点居中：多屏时输入条不会骑在屏缝上
        ax, ay, aw, _ah = primary_monitor_rect()
        if aw <= 0 or _ah <= 0:
            ax, ay, aw = vx, vy, vw
        self.width = max(360, min(680, aw - 80))
        self._x = ax + (aw - self.width) // 2
        self._y = ay + 96
        self._on_submit = on_submit
        self._on_cancel = on_cancel
        self.visible = False
        hinst = w.kernel32.GetModuleHandleW(None)
        hwnd = int(
            w.user32.CreateWindowExW(
                WS_EX_TOPMOST | WS_EX_TOOLWINDOW,
                "UACompanionInput",
                "UA Companion Input",
                WS_POPUP,
                self._x,
                self._y,
                self.width,
                self.HEIGHT,
                None,
                None,
                hinst,
                None,
            )
            or 0
        )
        if not hwnd:
            raise OSError("创建输入条窗口失败")
        self.hwnd = hwnd
        _input_windows[hwnd] = self
        self._font = int(
            w.gdi32.CreateFontW(
                18,
                0,
                0,
                0,
                400,
                0,
                0,
                0,
                1,
                0,
                0,
                5,
                0,
                "Microsoft YaHei UI",
            )
            or 0
        )
        edit = int(
            w.user32.CreateWindowExW(
                0,
                "EDIT",
                "",
                WS_CHILD | WS_VISIBLE | ES_AUTOHSCROLL,
                18,
                11,
                self.width - 36,
                34,
                ctypes.c_void_p(hwnd),
                ctypes.c_void_p(101),
                hinst,
                None,
            )
            or 0
        )
        if not edit:
            raise OSError("创建输入框失败")
        self.edit = edit
        if self._font:
            w.user32.SendMessageW(
                ctypes.c_void_p(edit), WM_SETFONT, ctypes.c_size_t(self._font), 1
            )
        cue = ctypes.create_unicode_buffer("让桌宠去做点什么…  Enter 发送 · Esc 取消")
        with contextlib.suppress(Exception):
            w.user32.SendMessageW(
                ctypes.c_void_p(edit),
                EM_SETCUEBANNER,
                1,
                ctypes.addressof(cue),
            )
        prev = int(
            w.set_window_long(
                ctypes.c_void_p(edit), GWLP_WNDPROC, ctypes.cast(_edit_proc_ref, ctypes.c_void_p).value or 0
            )
        )
        _edit_prev[edit] = prev
        _edit_owner[edit] = self

    def show(self) -> None:
        w = self._w
        self.visible = True
        w.user32.SetWindowPos(
            ctypes.c_void_p(self.hwnd),
            ctypes.c_void_p(HWND_TOPMOST),
            self._x,
            self._y,
            self.width,
            self.HEIGHT,
            SWP_SHOWWINDOW,
        )
        w.user32.ShowWindow(ctypes.c_void_p(self.hwnd), SW_SHOW)
        self._set_text("")
        w.user32.SetForegroundWindow(ctypes.c_void_p(self.hwnd))
        w.user32.SetFocus(ctypes.c_void_p(self.edit))

    def hide(self) -> None:
        if not self.visible:
            return
        self.visible = False
        self._w.user32.ShowWindow(ctypes.c_void_p(self.hwnd), SW_HIDE)

    def _set_text(self, text: str) -> None:
        with contextlib.suppress(Exception):
            buffer = ctypes.create_unicode_buffer(text)
            self._w.user32.SendMessageW(
                ctypes.c_void_p(self.edit), WM_SETTEXT, 0, ctypes.addressof(buffer)
            )

    def _get_text(self) -> str:
        length = int(self._w.user32.GetWindowTextLengthW(ctypes.c_void_p(self.edit)))
        buffer = ctypes.create_unicode_buffer(length + 1)
        self._w.user32.GetWindowTextW(ctypes.c_void_p(self.edit), buffer, length + 1)
        return buffer.value.strip()

    def _submit(self) -> None:
        text = self._get_text()
        self.hide()
        if text:
            with contextlib.suppress(Exception):
                self._on_submit(text)

    def _cancel(self, *, keep_hidden: bool = False) -> None:
        if not keep_hidden:
            self.hide()
        with contextlib.suppress(Exception):
            self._on_cancel()

    def destroy(self) -> None:
        with contextlib.suppress(Exception):
            self._w.user32.DestroyWindow(ctypes.c_void_p(self.hwnd))
        _input_windows.pop(self.hwnd, None)
        _edit_owner.pop(getattr(self, "edit", 0), None)
        if getattr(self, "_font", 0):
            with contextlib.suppress(Exception):
                self._w.gdi32.DeleteObject(ctypes.c_void_p(self._font))


def pump_messages() -> None:
    """抽干本线程消息队列（不阻塞）。"""
    w = _win()
    msg = _MSG()
    while w.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
        w.user32.TranslateMessage(ctypes.byref(msg))
        w.user32.DispatchMessageW(ctypes.byref(msg))


def sleep(seconds: float) -> None:
    time.sleep(seconds)
