"""Windows 桌面控制器（ctypes 直调 Win32，无第三方依赖）。

只做四类事：窗口枚举/定位、窗口切换与移动、鼠标键盘输入、屏幕截取。

- 所有 Win32 调用集中在 `_Win32Backend`（只在本机为 Windows 时才构造）；
  `DesktopController` 负责参数校验、窗口匹配、可用性判断与错误归因，
  测试可以注入假后端，不必真的移动鼠标。
- `DesktopControl` 是进程级控制模式状态机（由 Runtime 持有，经服务袋
  `ctx.services["desktop_control"]` 提供给工具）：进入控制模式必须经
  `windows_control_mode` 审批开启，退出即交还控制。
- 非 Windows 上一律抛出明确的不可用错误（`DesktopUnavailableError`），
  不做"假装成功"的空实现。
"""

from __future__ import annotations

import ctypes
import struct
import sys
import zlib
from collections.abc import Sequence
from ctypes import (
    POINTER,
    Structure,
    byref,
    c_int,
    c_long,
    c_uint,
    c_ulong,
    c_ushort,
    c_void_p,
    c_wchar_p,
    sizeof,
)
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol

from universal_agent.kernel.clock import Clock, SystemClock
from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import JsonValue

# —— 参数边界（工具层与控制器共用同一口径）——
MAX_WINDOW_LIMIT = 50
MIN_WINDOW_SIZE = 100
MAX_WINDOW_SIZE = 10_000
MAX_COORD = 30_000
MAX_OPEN_TARGET_CHARS = 1_000
MAX_TYPE_CHARS = 2_000
MAX_KEY_CHARS = 40
MAX_SCROLL_CLICKS = 50

# 鼠标事件标志（mouse_event / SendInput 共用）
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_MIDDLEDOWN = 0x0020
_MOUSEEVENTF_MIDDLEUP = 0x0040
_MOUSEEVENTF_WHEEL = 0x0800
_CLICK_BUTTONS = frozenset({"left", "right", "middle"})

# 键盘事件标志（SendInput）
_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004

# Win32 常量
_SW_RESTORE = 9
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SRCCOPY = 0x00CC0020
_DIB_RGB_COLORS = 0
_BI_RGB = 0
_SM_CXSCREEN = 0
_SM_CYSCREEN = 1


def clip_target(target: str, limit: int = 120) -> str:
    """把打开目标裁到提示/回执可读长度：超长保留前 `limit - 3` 字符并加 `...`。"""
    return target if len(target) <= limit else target[: limit - 3] + "..."


class DesktopError(Exception):
    """桌面操作失败（含可归因错误码）；工具层把它映射成 ToolOutcome。"""

    def __init__(self, message: str, *, code: ErrorCode = ErrorCode.TOOL_FAILED) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class DesktopUnavailableError(DesktopError):
    """当前平台不支持桌面控制（仅 Windows）。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=ErrorCode.CONFIG_INVALID)


@dataclass(frozen=True, slots=True)
class WindowInfo:
    """一个可见顶层窗口的快照。"""

    window_id: int
    title: str
    process: str = ""
    pid: int = 0
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    minimized: bool = False

    def as_dict(self) -> dict[str, JsonValue]:
        return {
            "window_id": self.window_id,
            "title": self.title,
            "process": self.process,
            "pid": self.pid,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "minimized": self.minimized,
        }


@dataclass(frozen=True, slots=True)
class DesktopState:
    """桌面只读观察：屏幕尺寸、鼠标位置与前台窗口。"""

    screen_width: int
    screen_height: int
    cursor_x: int
    cursor_y: int
    foreground: WindowInfo | None = None


@dataclass(frozen=True, slots=True)
class FocusResult:
    """切窗口的结果：窗口信息 + 是否真的到了前台（不假设成功）。"""

    window: WindowInfo
    focused: bool


@dataclass(frozen=True, slots=True)
class CaptureResult:
    """截屏结果：PNG 字节与尺寸；window 为空表示整屏。"""

    width: int
    height: int
    png: bytes
    window: WindowInfo | None = None


@dataclass(frozen=True, slots=True)
class ControlModeState:
    """控制模式状态快照（给工具结果与后续判断用）。"""

    active: bool
    session_id: str | None = None
    reason: str = ""
    entered_at: str = ""
    platform: str = "win32"
    available: bool = True

    def as_dict(self) -> dict[str, JsonValue]:
        return {
            "active": self.active,
            "session_id": self.session_id,
            "reason": self.reason,
            "entered_at": self.entered_at,
            "platform": self.platform,
            "available": self.available,
        }


# —— 按键名 → 虚拟键码（纯数据，跨平台可测）——

MODIFIER_KEYS: dict[str, int] = {
    "ctrl": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "win": 0x5B,
}
_MODIFIER_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "option": "alt",
    "meta": "win",
    "cmd": "win",
    "command": "win",
}
_NAMED_KEYS: dict[str, int] = {
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "ins": 0x2D,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "capslock": 0x14,
    "printscreen": 0x2C,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
}
_PUNCTUATION_KEYS: dict[str, int] = {
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
}
_KEY_HELP = (
    "可用：字母/数字、f1–f12、enter/tab/esc/space/backspace/delete/insert/"
    "home/end/pageup/pagedown/方向键/常见符号，并可用 ctrl/shift/alt/win 组合（如 ctrl+c）"
)


def normalize_key_combo(key: str, modifiers: Sequence[str] = ()) -> tuple[str, tuple[str, ...]]:
    """校验并规范化按键组合（返回 (主键, 去重后的修饰键)）。

    支持 `key="ctrl+c"` 的写法，也支持 `key="c", modifiers=["ctrl"]`；
    两种写法合并后去重。非法键名抛 `DesktopError(TOOL_INVALID_ARGUMENTS)`。
    """
    raw = key.strip().lower()
    if not raw or len(raw) > MAX_KEY_CHARS:
        raise DesktopError(
            f"key 不能为空且不超过 {MAX_KEY_CHARS} 字符。{_KEY_HELP}。",
            code=ErrorCode.TOOL_INVALID_ARGUMENTS,
        )
    parts = [part.strip().lower() for part in raw.split("+")]
    if any(not part for part in parts):
        raise DesktopError(
            f"按键格式无效：{key!r}（示例：enter、a、f5、ctrl+c）。{_KEY_HELP}。",
            code=ErrorCode.TOOL_INVALID_ARGUMENTS,
        )
    main_key = parts[-1]
    raw_modifiers = list(parts[:-1])
    for extra in modifiers:
        if not isinstance(extra, str):
            raise DesktopError(
                "modifiers 的每一项都必须是字符串（ctrl/shift/alt/win）。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        raw_modifiers.append(extra.strip().lower())
    if not _is_valid_main_key(main_key):
        raise DesktopError(
            f"不支持的按键：{main_key!r}。{_KEY_HELP}。",
            code=ErrorCode.TOOL_INVALID_ARGUMENTS,
        )
    normalized: list[str] = []
    for raw_mod in raw_modifiers:
        canonical = _MODIFIER_ALIASES.get(raw_mod, raw_mod)
        if canonical not in MODIFIER_KEYS:
            raise DesktopError(
                f"不支持的修饰键：{raw_mod!r}（可用：ctrl / shift / alt / win）。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        if canonical not in normalized:
            normalized.append(canonical)
    return main_key, tuple(normalized)


def _is_valid_main_key(name: str) -> bool:
    if name in _NAMED_KEYS or name in MODIFIER_KEYS or name in _PUNCTUATION_KEYS:
        return True
    return len(name) == 1 and name.isascii() and name.isalnum()


def resolve_key(key: str, modifiers: Sequence[str] = ()) -> tuple[tuple[int, ...], int]:
    """把按键组合解析成 (修饰键虚拟键码元组, 主键虚拟键码)。"""
    key_name, mod_names = normalize_key_combo(key, modifiers)
    modifier_vks = tuple(MODIFIER_KEYS[name] for name in mod_names)
    if key_name in MODIFIER_KEYS:
        vk = MODIFIER_KEYS[key_name]
    elif key_name in _NAMED_KEYS:
        vk = _NAMED_KEYS[key_name]
    elif key_name in _PUNCTUATION_KEYS:
        vk = _PUNCTUATION_KEYS[key_name]
    elif len(key_name) == 1 and key_name.isascii() and key_name.isalnum():
        vk = ord(key_name.upper())
    else:  # pragma: no cover - normalize_key_combo 已先校验
        raise DesktopError(f"不支持的按键：{key_name!r}。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
    return modifier_vks, vk


def encode_png(width: int, height: int, bgra: bytes) -> bytes:
    """把 GetDIBits 的 32 位 BGRA 像素（自上而下）编码成标准 RGB PNG。"""
    if width <= 0 or height <= 0:
        raise DesktopError("截图像素尺寸无效。")
    stride = width * 4
    if len(bgra) != stride * height:
        raise DesktopError("截图像素数据长度与尺寸不一致。")
    raw = bytearray()
    for y in range(height):
        row = bgra[y * stride : (y + 1) * stride]
        raw.append(0)  # 每行过滤器类型 None
        rgb = bytearray(width * 3)
        rgb[0::3] = row[2::4]
        rgb[1::3] = row[1::4]
        rgb[2::3] = row[0::4]
        raw.extend(rgb)

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + chunk(b"IEND", b"")
    )


def _validate_coords(x: int, y: int) -> None:
    if not (-MAX_COORD <= x <= MAX_COORD and -MAX_COORD <= y <= MAX_COORD):
        raise DesktopError(
            f"屏幕坐标超出范围（±{MAX_COORD}）：({x}, {y})。",
            code=ErrorCode.TOOL_INVALID_ARGUMENTS,
        )


class DesktopBackend(Protocol):
    """桌面后端最小契约（真实实现 `_Win32Backend`，测试注入假后端）。"""

    def enumerate_windows(self) -> list[WindowInfo]: ...

    def window_by_id(self, window_id: int) -> WindowInfo | None: ...

    def foreground_window(self) -> WindowInfo | None: ...

    def screen_size(self) -> tuple[int, int]: ...

    def cursor_pos(self) -> tuple[int, int]: ...

    def set_cursor_pos(self, x: int, y: int) -> None: ...

    def focus_window(self, window_id: int) -> bool: ...

    def move_window(self, window_id: int, x: int, y: int, width: int, height: int) -> None: ...

    def open_target(self, target: str) -> None: ...

    def click(self, *, button: str, double: bool) -> None: ...

    def scroll(self, clicks: int) -> None: ...

    def send_text(self, text: str) -> None: ...

    def send_key(self, key: str, modifiers: Sequence[str]) -> None: ...

    def capture(self, left: int, top: int, width: int, height: int) -> tuple[int, int, bytes]: ...


class DesktopController:
    """桌面动作控制器：校验参数、匹配窗口、转发给后端并统一错误归因。"""

    def __init__(
        self,
        *,
        platform: str | None = None,
        backend: DesktopBackend | None = None,
    ) -> None:
        self._platform = platform if platform is not None else sys.platform
        self._backend = backend
        self._lazy_backend: DesktopBackend | None = None

    @property
    def platform(self) -> str:
        return self._platform

    @property
    def supported(self) -> bool:
        """是否可以用桌面控制：真实 Windows 平台，或测试注入了假后端。"""
        return self._backend is not None or self._platform == "win32"

    def _require_backend(self) -> DesktopBackend:
        if self._backend is not None:
            return self._backend
        if self._platform != "win32":
            raise DesktopUnavailableError(
                f"Windows 桌面控制仅在 Windows 上可用（当前平台：{self._platform}）。"
            )
        if self._lazy_backend is None:
            try:
                self._lazy_backend = _Win32Backend()
            except DesktopError:
                raise
            except Exception as exc:  # pragma: no cover - 依赖真实 Win32 环境
                raise DesktopUnavailableError(f"桌面控制初始化失败：{exc}。") from exc
        return self._lazy_backend

    # —— 只读观察 ——

    def list_windows(self, *, filter_text: str = "", limit: int = 20) -> list[WindowInfo]:
        backend = self._require_backend()
        if not (1 <= limit <= MAX_WINDOW_LIMIT):
            raise DesktopError(
                f"limit 必须在 1–{MAX_WINDOW_LIMIT} 之间。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        needle = filter_text.strip().lower()
        windows = [info for info in backend.enumerate_windows() if info.title.strip()]
        if needle:
            windows = [
                info
                for info in windows
                if needle in info.title.lower() or needle in info.process.lower()
            ]
        return windows[:limit]

    def get_state(self) -> DesktopState:
        backend = self._require_backend()
        width, height = backend.screen_size()
        cursor_x, cursor_y = backend.cursor_pos()
        return DesktopState(
            screen_width=width,
            screen_height=height,
            cursor_x=cursor_x,
            cursor_y=cursor_y,
            foreground=backend.foreground_window(),
        )

    def resolve_window(self, *, window_id: int | None = None, title: str = "") -> WindowInfo:
        """按 window_id 或标题子串定位唯一窗口；不唯一/找不到都明确报错。"""
        backend = self._require_backend()
        title = title.strip()
        if window_id is not None and title:
            raise DesktopError(
                "window_id 与 title 只能二选一。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        if window_id is None and not title:
            raise DesktopError(
                "需要提供 window_id 或 title（标题子串）之一。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        if window_id is not None:
            info = backend.window_by_id(int(window_id))
            if info is None:
                raise DesktopError(
                    f"未找到窗口 {window_id}（可能已关闭）。",
                    code=ErrorCode.TOOL_FAILED,
                )
            return info
        needle = title.lower()
        windows = [info for info in backend.enumerate_windows() if info.title.strip()]
        exact = [info for info in windows if info.title.strip().lower() == needle]
        matches = exact if exact else [info for info in windows if needle in info.title.lower()]
        if not matches:
            raise DesktopError(f"未找到标题包含「{title}」的可见窗口。", code=ErrorCode.TOOL_FAILED)
        if len(matches) > 1:
            preview = "；".join(f"[{info.window_id}] {info.title}" for info in matches[:3])
            raise DesktopError(
                f"标题「{title}」匹配到 {len(matches)} 个窗口，请提供更精确的标题或 "
                f"window_id：{preview}。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        return matches[0]

    # —— 窗口动作 ——

    def focus_window(self, *, window_id: int | None = None, title: str = "") -> FocusResult:
        backend = self._require_backend()
        info = self.resolve_window(window_id=window_id, title=title)
        focused = backend.focus_window(info.window_id)
        updated = backend.window_by_id(info.window_id) or info
        return FocusResult(window=updated, focused=focused)

    def move_window(
        self,
        *,
        window_id: int | None = None,
        title: str = "",
        x: int,
        y: int,
        width: int,
        height: int,
    ) -> WindowInfo:
        backend = self._require_backend()
        _validate_coords(x, y)
        if not (MIN_WINDOW_SIZE <= width <= MAX_WINDOW_SIZE) or not (
            MIN_WINDOW_SIZE <= height <= MAX_WINDOW_SIZE
        ):
            raise DesktopError(
                f"窗口尺寸必须在 {MIN_WINDOW_SIZE}–{MAX_WINDOW_SIZE} 之间。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        info = self.resolve_window(window_id=window_id, title=title)
        backend.move_window(info.window_id, x, y, width, height)
        updated = backend.window_by_id(info.window_id)
        if updated is None:
            return replace(info, x=x, y=y, width=width, height=height)
        return updated

    def open_file(self, target: str) -> None:
        backend = self._require_backend()
        cleaned = target.strip()
        if not cleaned:
            raise DesktopError("target 不能为空。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
        if len(cleaned) > MAX_OPEN_TARGET_CHARS:
            raise DesktopError(
                f"target 过长（最多 {MAX_OPEN_TARGET_CHARS} 字符）。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        backend.open_target(cleaned)

    # —— 输入动作 ——

    def click(
        self, x: int, y: int, *, button: str = "left", double: bool = False
    ) -> tuple[int, int]:
        backend = self._require_backend()
        normalized_button = button.strip().lower() or "left"
        if normalized_button not in _CLICK_BUTTONS:
            raise DesktopError(
                f"不支持的鼠标按键：{button!r}（可用：left / right / middle）。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        _validate_coords(x, y)
        backend.set_cursor_pos(x, y)
        backend.click(button=normalized_button, double=bool(double))
        return backend.cursor_pos()

    def scroll(self, clicks: int, *, x: int | None = None, y: int | None = None) -> None:
        backend = self._require_backend()
        if clicks == 0 or abs(clicks) > MAX_SCROLL_CLICKS:
            raise DesktopError(
                f"滚动格数必须是非零整数且绝对值 ≤{MAX_SCROLL_CLICKS}。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        if (x is None) != (y is None):
            raise DesktopError(
                "x 与 y 需同时提供或同时省略。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        if x is not None and y is not None:
            _validate_coords(x, y)
            backend.set_cursor_pos(x, y)
        backend.scroll(clicks)

    def type_text(self, text: str) -> int:
        backend = self._require_backend()
        if not text:
            raise DesktopError("text 不能为空。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
        if len(text) > MAX_TYPE_CHARS:
            raise DesktopError(
                f"text 过长（最多 {MAX_TYPE_CHARS} 字符）。",
                code=ErrorCode.TOOL_INVALID_ARGUMENTS,
            )
        backend.send_text(text)
        return len(text)

    def press_key(self, key: str, modifiers: Sequence[str] = ()) -> tuple[str, tuple[str, ...]]:
        backend = self._require_backend()
        key_name, mod_names = normalize_key_combo(key, modifiers)
        backend.send_key(key_name, mod_names)
        return key_name, mod_names

    # —— 截屏 ——

    def screenshot(self, *, window_id: int | None = None, title: str = "") -> CaptureResult:
        backend = self._require_backend()
        window: WindowInfo | None = None
        screen_w, screen_h = backend.screen_size()
        if screen_w <= 0 or screen_h <= 0:
            raise DesktopError("屏幕尺寸无效，无法截屏。", code=ErrorCode.TOOL_FAILED)
        if window_id is not None or title.strip():
            window = self.resolve_window(window_id=window_id, title=title)
            if window.width <= 0 or window.height <= 0:
                raise DesktopError(
                    f"窗口「{window.title}」尺寸无效，无法截屏。", code=ErrorCode.TOOL_FAILED
                )
            x1 = max(0, window.x)
            y1 = max(0, window.y)
            x2 = min(screen_w, window.x + window.width)
            y2 = min(screen_h, window.y + window.height)
            if x2 <= x1 or y2 <= y1:
                raise DesktopError(
                    f"窗口「{window.title}」不在屏幕可见区域内（可能已最小化或移到屏幕外），"
                    "无法截屏。",
                    code=ErrorCode.TOOL_FAILED,
                )
            left, top, width, height = x1, y1, x2 - x1, y2 - y1
        else:
            left, top, width, height = 0, 0, screen_w, screen_h
        cap_w, cap_h, bgra = backend.capture(left, top, width, height)
        png = encode_png(cap_w, cap_h, bgra)
        return CaptureResult(width=cap_w, height=cap_h, png=png, window=window)


class DesktopControl:
    """桌面控制服务：进程级控制模式状态 + 控制器（由 Runtime 持有）。"""

    def __init__(
        self,
        *,
        controller: DesktopController | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._controller = controller if controller is not None else DesktopController()
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._active = False
        self._session_id: str | None = None
        self._reason = ""
        self._entered_at: datetime | None = None

    @property
    def controller(self) -> DesktopController:
        return self._controller

    @property
    def platform(self) -> str:
        return self._controller.platform

    @property
    def available(self) -> bool:
        return self._controller.supported

    @property
    def active(self) -> bool:
        return self._active

    def enter(self, *, session_id: str, reason: str = "") -> bool:
        """进入控制模式；返回此前是否已经处于控制模式（已开启时保留原记录）。"""
        if self._active:
            return True
        self._active = True
        self._session_id = session_id
        self._reason = reason.strip()
        self._entered_at = self._clock.now()
        return False

    def exit(self) -> bool:
        """退出控制模式并交还控制；返回此前是否处于控制模式。"""
        was_active = self._active
        self._active = False
        self._session_id = None
        self._reason = ""
        self._entered_at = None
        return was_active

    def state(self) -> ControlModeState:
        return ControlModeState(
            active=self._active,
            session_id=self._session_id,
            reason=self._reason,
            entered_at=self._entered_at.isoformat() if self._entered_at is not None else "",
            platform=self._controller.platform,
            available=self._controller.supported,
        )


# —— Win32 ctypes 结构（模块级定义；结构体定义本身不调用任何 Win32 API）——

_ULONG_PTR = ctypes.c_size_t


class _RECT(Structure):
    _fields_ = [("left", c_long), ("top", c_long), ("right", c_long), ("bottom", c_long)]


class _POINT(Structure):
    _fields_ = [("x", c_long), ("y", c_long)]


class _BITMAPINFOHEADER(Structure):
    _fields_ = [
        ("biSize", c_uint),
        ("biWidth", c_long),
        ("biHeight", c_long),
        ("biPlanes", c_ushort),
        ("biBitCount", c_ushort),
        ("biCompression", c_uint),
        ("biSizeImage", c_uint),
        ("biXPelsPerMeter", c_long),
        ("biYPelsPerMeter", c_long),
        ("biClrUsed", c_uint),
        ("biClrImportant", c_uint),
    ]


class _BITMAPINFO(Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", c_uint * 3)]


class _MOUSEINPUT(Structure):
    _fields_ = [
        ("dx", c_long),
        ("dy", c_long),
        ("mouseData", c_ulong),
        ("dwFlags", c_ulong),
        ("time", c_ulong),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(Structure):
    _fields_ = [
        ("wVk", c_ushort),
        ("wScan", c_ushort),
        ("dwFlags", c_ulong),
        ("time", c_ulong),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(Structure):
    _fields_ = [("uMsg", c_ulong), ("wParamL", c_ushort), ("wParamH", c_ushort)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(Structure):
    _fields_ = [("type", c_ulong), ("u", _INPUTUNION)]


def _win_last_error() -> int:
    getter = getattr(ctypes, "get_last_error", None)
    if callable(getter):
        return int(getter())
    return 0  # pragma: no cover - 非 Windows 不会走到


class _Win32Backend:
    """Win32 后端：所有 ctypes / Win32 API 调用都集中在这里。"""

    def __init__(self) -> None:
        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:  # pragma: no cover - 非 Windows 由上层拦截
            raise DesktopUnavailableError("Windows 桌面控制仅在 Windows 上可用。")
        try:
            self._user32: Any = win_dll("user32", use_last_error=True)
            self._kernel32: Any = win_dll("kernel32", use_last_error=True)
            self._gdi32: Any = win_dll("gdi32", use_last_error=True)
            self._shell32: Any = win_dll("shell32", use_last_error=True)
        except OSError as exc:  # pragma: no cover - 依赖真实 Win32 环境
            raise DesktopUnavailableError(
                f"桌面控制初始化失败：无法加载 Win32 DLL（{exc}）。"
            ) from exc
        self._setup_prototypes()
        callback_factory = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
        self._enum_proc_type: Any = callback_factory(c_int, c_void_p, c_void_p)

    def _setup_prototypes(self) -> None:
        user32 = self._user32
        kernel32 = self._kernel32
        gdi32 = self._gdi32
        shell32 = self._shell32
        user32.EnumWindows.restype = c_int
        user32.IsWindow.argtypes = [c_void_p]
        user32.IsWindow.restype = c_int
        user32.IsWindowVisible.argtypes = [c_void_p]
        user32.IsWindowVisible.restype = c_int
        user32.IsIconic.argtypes = [c_void_p]
        user32.IsIconic.restype = c_int
        user32.GetWindowTextLengthW.argtypes = [c_void_p]
        user32.GetWindowTextLengthW.restype = c_int
        user32.GetWindowTextW.argtypes = [c_void_p, c_void_p, c_int]
        user32.GetWindowTextW.restype = c_int
        user32.GetWindowRect.argtypes = [c_void_p, POINTER(_RECT)]
        user32.GetWindowRect.restype = c_int
        user32.GetWindowThreadProcessId.argtypes = [c_void_p, POINTER(c_ulong)]
        user32.GetWindowThreadProcessId.restype = c_ulong
        user32.GetForegroundWindow.restype = c_void_p
        user32.GetSystemMetrics.argtypes = [c_int]
        user32.GetSystemMetrics.restype = c_int
        user32.GetCursorPos.argtypes = [POINTER(_POINT)]
        user32.GetCursorPos.restype = c_int
        user32.SetCursorPos.argtypes = [c_int, c_int]
        user32.SetCursorPos.restype = c_int
        user32.ShowWindow.argtypes = [c_void_p, c_int]
        user32.ShowWindow.restype = c_int
        user32.SetForegroundWindow.argtypes = [c_void_p]
        user32.SetForegroundWindow.restype = c_int
        user32.SetWindowPos.argtypes = [
            c_void_p,
            c_void_p,
            c_int,
            c_int,
            c_int,
            c_int,
            c_uint,
        ]
        user32.SetWindowPos.restype = c_int
        user32.mouse_event.argtypes = [c_uint, c_uint, c_uint, c_uint, _ULONG_PTR]
        user32.mouse_event.restype = None
        user32.SendInput.argtypes = [c_uint, POINTER(_INPUT), c_int]
        user32.SendInput.restype = c_uint
        user32.MapVirtualKeyW.argtypes = [c_uint, c_uint]
        user32.MapVirtualKeyW.restype = c_uint
        user32.GetDC.argtypes = [c_void_p]
        user32.GetDC.restype = c_void_p
        user32.ReleaseDC.argtypes = [c_void_p, c_void_p]
        user32.ReleaseDC.restype = c_int

        kernel32.OpenProcess.argtypes = [c_uint, c_int, c_ulong]
        kernel32.OpenProcess.restype = c_void_p
        kernel32.CloseHandle.argtypes = [c_void_p]
        kernel32.CloseHandle.restype = c_int
        kernel32.QueryFullProcessImageNameW.argtypes = [
            c_void_p,
            c_ulong,
            c_void_p,
            POINTER(c_ulong),
        ]
        kernel32.QueryFullProcessImageNameW.restype = c_int

        gdi32.CreateCompatibleDC.argtypes = [c_void_p]
        gdi32.CreateCompatibleDC.restype = c_void_p
        gdi32.CreateCompatibleBitmap.argtypes = [c_void_p, c_int, c_int]
        gdi32.CreateCompatibleBitmap.restype = c_void_p
        gdi32.SelectObject.argtypes = [c_void_p, c_void_p]
        gdi32.SelectObject.restype = c_void_p
        gdi32.BitBlt.argtypes = [
            c_void_p,
            c_int,
            c_int,
            c_int,
            c_int,
            c_void_p,
            c_int,
            c_int,
            c_uint,
        ]
        gdi32.BitBlt.restype = c_int
        gdi32.GetDIBits.argtypes = [
            c_void_p,
            c_void_p,
            c_uint,
            c_uint,
            c_void_p,
            POINTER(_BITMAPINFO),
            c_uint,
        ]
        gdi32.GetDIBits.restype = c_int
        gdi32.DeleteObject.argtypes = [c_void_p]
        gdi32.DeleteObject.restype = c_int
        gdi32.DeleteDC.argtypes = [c_void_p]
        gdi32.DeleteDC.restype = c_int

        shell32.ShellExecuteW.argtypes = [
            c_void_p,
            c_wchar_p,
            c_wchar_p,
            c_wchar_p,
            c_wchar_p,
            c_int,
        ]
        shell32.ShellExecuteW.restype = c_void_p

    # —— 窗口信息 ——

    def _window_title(self, hwnd: int) -> str:
        length = int(self._user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        self._user32.GetWindowTextW(hwnd, ctypes.cast(buffer, c_void_p), length + 1)
        return str(buffer.value)

    def _process_name(self, pid: int) -> str:
        if pid <= 0:
            return ""
        handle = self._kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return ""
        try:
            size = c_ulong(520)
            buffer = ctypes.create_unicode_buffer(520)
            ok = self._kernel32.QueryFullProcessImageNameW(
                handle, 0, ctypes.cast(buffer, c_void_p), byref(size)
            )
            if not ok:
                return ""
            full = str(buffer.value)
        finally:
            self._kernel32.CloseHandle(handle)
        return full.replace("\\", "/").rsplit("/", 1)[-1]

    def _window_info(self, hwnd: int, *, title: str | None = None) -> WindowInfo | None:
        rect = _RECT()
        if not self._user32.GetWindowRect(hwnd, byref(rect)):
            return None
        pid = c_ulong(0)
        self._user32.GetWindowThreadProcessId(hwnd, byref(pid))
        pid_value = int(pid.value)
        return WindowInfo(
            window_id=int(hwnd),
            title=self._window_title(hwnd) if title is None else title,
            process=self._process_name(pid_value),
            pid=pid_value,
            x=int(rect.left),
            y=int(rect.top),
            width=int(rect.right - rect.left),
            height=int(rect.bottom - rect.top),
            minimized=bool(self._user32.IsIconic(hwnd)),
        )

    def enumerate_windows(self) -> list[WindowInfo]:
        windows: list[WindowInfo] = []

        def _callback(hwnd: int | None, _lparam: int | None) -> int:
            if not hwnd:
                return 1
            try:
                handle = int(hwnd)
                if not self._user32.IsWindowVisible(handle):
                    return 1
                info = self._window_info(handle)
            except Exception:  # pragma: no cover - 单个窗口读取失败不拖垮枚举
                return 1
            if info is not None:
                windows.append(info)
            return 1

        callback = self._enum_proc_type(_callback)
        self._user32.EnumWindows(callback, 0)
        return windows

    def window_by_id(self, window_id: int) -> WindowInfo | None:
        if not window_id or not self._user32.IsWindow(window_id):
            return None
        return self._window_info(window_id)

    def foreground_window(self) -> WindowInfo | None:
        hwnd = self._user32.GetForegroundWindow()
        if not hwnd:
            return None
        return self._window_info(int(hwnd))

    # —— 屏幕 / 光标 ——

    def screen_size(self) -> tuple[int, int]:
        width = int(self._user32.GetSystemMetrics(_SM_CXSCREEN))
        height = int(self._user32.GetSystemMetrics(_SM_CYSCREEN))
        return width, height

    def cursor_pos(self) -> tuple[int, int]:
        point = _POINT()
        if not self._user32.GetCursorPos(byref(point)):
            raise DesktopError(f"读取鼠标位置失败（Win32 错误码 {_win_last_error()}）。")
        return int(point.x), int(point.y)

    def set_cursor_pos(self, x: int, y: int) -> None:
        if not self._user32.SetCursorPos(x, y):
            raise DesktopError(f"移动鼠标到 ({x}, {y}) 失败（Win32 错误码 {_win_last_error()}）。")

    # —— 窗口动作 ——

    def focus_window(self, window_id: int) -> bool:
        if bool(self._user32.IsIconic(window_id)):
            self._user32.ShowWindow(window_id, _SW_RESTORE)
        self._user32.SetForegroundWindow(window_id)
        current = self._user32.GetForegroundWindow()
        return bool(current) and int(current) == int(window_id)

    def move_window(self, window_id: int, x: int, y: int, width: int, height: int) -> None:
        flags = _SWP_NOZORDER | _SWP_NOACTIVATE
        ok = self._user32.SetWindowPos(window_id, None, x, y, width, height, flags)
        if not ok:
            raise DesktopError(f"移动/缩放窗口失败（Win32 错误码 {_win_last_error()}）。")

    def open_target(self, target: str) -> None:
        result = self._shell32.ShellExecuteW(None, "open", target, None, None, 1)
        code = int(result) if isinstance(result, int) else 0
        if code <= 32:
            clipped = clip_target(target)
            raise DesktopError(f"打开目标失败：ShellExecuteW 返回 {code}（目标：{clipped}）。")

    # —— 鼠标 / 键盘 ——

    def click(self, *, button: str, double: bool) -> None:
        if button == "right":
            down, up = _MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP
        elif button == "middle":
            down, up = _MOUSEEVENTF_MIDDLEDOWN, _MOUSEEVENTF_MIDDLEUP
        else:
            down, up = _MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP
        rounds = 2 if double else 1
        for _ in range(rounds):
            self._user32.mouse_event(down, 0, 0, 0, 0)
            self._user32.mouse_event(up, 0, 0, 0, 0)

    def scroll(self, clicks: int) -> None:
        delta = (clicks * 120) & 0xFFFFFFFF
        self._user32.mouse_event(_MOUSEEVENTF_WHEEL, 0, 0, delta, 0)

    def _key_input(self, vk: int, scan: int, flags: int) -> _INPUT:
        item = _INPUT()
        item.type = _INPUT_KEYBOARD
        item.u.ki.wVk = vk
        item.u.ki.wScan = scan
        item.u.ki.dwFlags = flags
        item.u.ki.time = 0
        item.u.ki.dwExtraInfo = 0
        return item

    def _send_inputs(self, inputs: list[_INPUT]) -> None:
        if not inputs:
            return
        array = (_INPUT * len(inputs))(*inputs)
        sent = int(self._user32.SendInput(len(inputs), array, sizeof(_INPUT)))
        if sent != len(inputs):
            raise DesktopError(f"发送键盘/鼠标输入失败（Win32 错误码 {_win_last_error()}）。")

    def send_text(self, text: str) -> None:
        encoded = text.encode("utf-16-le")
        inputs: list[_INPUT] = []
        for index in range(0, len(encoded), 2):
            scan = int.from_bytes(encoded[index : index + 2], "little")
            inputs.append(self._key_input(0, scan, _KEYEVENTF_UNICODE))
            inputs.append(self._key_input(0, scan, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP))
        self._send_inputs(inputs)

    def send_key(self, key: str, modifiers: Sequence[str]) -> None:
        modifier_vks, vk = resolve_key(key, modifiers)

        def scan_of(code: int) -> int:
            return int(self._user32.MapVirtualKeyW(code, 0))

        inputs: list[_INPUT] = []
        for modifier_vk in modifier_vks:
            inputs.append(self._key_input(modifier_vk, scan_of(modifier_vk), 0))
        scan = scan_of(vk)
        inputs.append(self._key_input(vk, scan, 0))
        inputs.append(self._key_input(vk, scan, _KEYEVENTF_KEYUP))
        for modifier_vk in reversed(modifier_vks):
            inputs.append(self._key_input(modifier_vk, scan_of(modifier_vk), _KEYEVENTF_KEYUP))
        self._send_inputs(inputs)

    # —— 截屏 ——

    def capture(self, left: int, top: int, width: int, height: int) -> tuple[int, int, bytes]:
        if width <= 0 or height <= 0:
            raise DesktopError("截屏区域尺寸无效。")
        screen_dc = self._user32.GetDC(None)
        if not screen_dc:
            raise DesktopError("截屏失败：无法获取屏幕设备上下文。")
        mem_dc = None
        bitmap = None
        old = None
        try:
            mem_dc = self._gdi32.CreateCompatibleDC(screen_dc)
            bitmap = self._gdi32.CreateCompatibleBitmap(screen_dc, width, height)
            if not mem_dc or not bitmap:
                raise DesktopError("截屏失败：无法创建兼容位图。")
            old = self._gdi32.SelectObject(mem_dc, bitmap)
            if not self._gdi32.BitBlt(mem_dc, 0, 0, width, height, screen_dc, left, top, _SRCCOPY):
                raise DesktopError(
                    f"截屏失败：复制屏幕内容失败（Win32 错误码 {_win_last_error()}）。"
                )
            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = width
            # 负高度 = 自上而下的像素行，省去编码时翻转。
            bmi.bmiHeader.biHeight = -height
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = _BI_RGB
            buffer = (ctypes.c_ubyte * (width * height * 4))()
            lines = int(
                self._gdi32.GetDIBits(
                    mem_dc,
                    bitmap,
                    0,
                    height,
                    ctypes.cast(buffer, c_void_p),
                    byref(bmi),
                    _DIB_RGB_COLORS,
                )
            )
            if lines != height:
                raise DesktopError("截屏失败：读取像素数据不完整。")
            return width, height, bytes(buffer)
        finally:
            if mem_dc and old:
                self._gdi32.SelectObject(mem_dc, old)
            if bitmap:
                self._gdi32.DeleteObject(bitmap)
            if mem_dc:
                self._gdi32.DeleteDC(mem_dc)
            self._user32.ReleaseDC(None, screen_dc)


__all__ = [
    "MAX_COORD",
    "MAX_KEY_CHARS",
    "MAX_OPEN_TARGET_CHARS",
    "MAX_SCROLL_CLICKS",
    "MAX_TYPE_CHARS",
    "MAX_WINDOW_LIMIT",
    "MAX_WINDOW_SIZE",
    "MIN_WINDOW_SIZE",
    "MODIFIER_KEYS",
    "CaptureResult",
    "ControlModeState",
    "DesktopBackend",
    "DesktopControl",
    "DesktopController",
    "DesktopError",
    "DesktopState",
    "DesktopUnavailableError",
    "FocusResult",
    "WindowInfo",
    "clip_target",
    "encode_png",
    "normalize_key_combo",
    "resolve_key",
]
