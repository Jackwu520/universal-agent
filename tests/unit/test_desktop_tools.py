"""P2-5 Windows 桌面控制工具与控制器单测（不触碰真实操作系统）。

覆盖：
- 3 个工具的名称/元数据/危险等级（`windows_control_mode(enter)` 为 DESTRUCTIVE +
  always_confirm；`app_control` 按动作细化危险等级）；
- 控制模式状态机：enter → 再次 enter 保留原记录 → status → exit → 未开启时 exit；
- 未进入控制模式时 `app_control` 的输入/点击/截屏类动作被 TOOL_DENIED 拦下，
  只读动作（list_windows/get_state）无需模式；
- 假后端驱动 10 个动作的参数校验、结果文本、动作状态与错误映射（输入不回显）；
- 截屏保存到工作区 `.ua/screenshots/` 并附 ToolImage，窗口截屏按窗口矩形裁剪；
- 非 Windows 平台：`app_control`/`windows_control_mode` 明确不可用，`query_app_action`
  静态目录仍可用；
- `query_app_action` 的模糊检索、分组过滤与未知分组/无匹配提示；
- 按键组合规范化、按键表、PNG 编码等纯函数。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.execution.local import LocalExecution, Workspace
from universal_agent.tool.types import ActionStatus, ToolContext
from universal_agent.world.desktop.controller import (
    ControlModeState,
    DesktopControl,
    DesktopController,
    DesktopError,
    WindowInfo,
    encode_png,
    normalize_key_combo,
    resolve_key,
)
from universal_agent.world.desktop.tools import (
    AppControlArgs,
    QueryAppActionArgs,
    WindowsControlModeArgs,
    app_control,
    build_desktop_tools,
    query_app_action,
    windows_control_mode,
)

EXPECTED_TOOL_NAMES = {"app_control", "query_app_action", "windows_control_mode"}


class _FakeBackend:
    """内存假后端：记录所有调用，不碰任何 Win32 API。"""

    def __init__(
        self,
        windows: list[WindowInfo] | None = None,
        screen: tuple[int, int] = (1920, 1080),
    ) -> None:
        self.windows: list[WindowInfo] = list(windows or [])
        self.screen = screen
        self.cursor = (10, 20)
        self.focus_ok = True
        self.calls: list[tuple[Any, ...]] = []

    def enumerate_windows(self) -> list[WindowInfo]:
        return list(self.windows)

    def window_by_id(self, window_id: int) -> WindowInfo | None:
        for info in self.windows:
            if info.window_id == window_id:
                return info
        return None

    def foreground_window(self) -> WindowInfo | None:
        return self.windows[0] if self.windows else None

    def screen_size(self) -> tuple[int, int]:
        return self.screen

    def cursor_pos(self) -> tuple[int, int]:
        return self.cursor

    def set_cursor_pos(self, x: int, y: int) -> None:
        self.cursor = (x, y)
        self.calls.append(("set_cursor_pos", x, y))

    def focus_window(self, window_id: int) -> bool:
        self.calls.append(("focus_window", window_id))
        return self.focus_ok

    def move_window(self, window_id: int, x: int, y: int, width: int, height: int) -> None:
        self.calls.append(("move_window", window_id, x, y, width, height))
        for idx, info in enumerate(self.windows):
            if info.window_id == window_id:
                self.windows[idx] = WindowInfo(
                    window_id=info.window_id,
                    title=info.title,
                    process=info.process,
                    pid=info.pid,
                    x=x,
                    y=y,
                    width=width,
                    height=height,
                    minimized=info.minimized,
                )

    def open_target(self, target: str) -> None:
        self.calls.append(("open_target", target))

    def click(self, *, button: str, double: bool) -> None:
        self.calls.append(("click", button, double))

    def scroll(self, clicks: int) -> None:
        self.calls.append(("scroll", clicks))

    def send_text(self, text: str) -> None:
        self.calls.append(("send_text", text))

    def send_key(self, key: str, modifiers: tuple[str, ...]) -> None:
        self.calls.append(("send_key", key, tuple(modifiers)))

    def capture(self, left: int, top: int, width: int, height: int) -> tuple[int, int, bytes]:
        self.calls.append(("capture", left, top, width, height))
        # BGRA：B=30, G=20, R=10, A=255
        return width, height, bytes([30, 20, 10, 255]) * (width * height)


def _windows() -> list[WindowInfo]:
    return [
        WindowInfo(
            window_id=101,
            title="记事本 - 草稿.txt",
            process="notepad.exe",
            pid=42,
            x=100,
            y=80,
            width=400,
            height=300,
        ),
        WindowInfo(
            window_id=202,
            title="计算器",
            process="calc.exe",
            pid=43,
            x=500,
            y=200,
            width=300,
            height=420,
        ),
    ]


def _control(
    *,
    backend: _FakeBackend | None = None,
    platform: str = "win32",
) -> tuple[DesktopControl, _FakeBackend]:
    fake = backend if backend is not None else _FakeBackend(_windows())
    controller = DesktopController(platform=platform, backend=fake if platform == "win32" else None)
    return DesktopControl(controller=controller), fake


def _ctx(
    services: dict[str, object] | None = None,
    *,
    session_id: str = "s1",
) -> ToolContext:
    return ToolContext(session_id=session_id, turn=1, step=1, services=services or {})


def _services(control: DesktopControl, tmp_path: Path | None = None) -> dict[str, object]:
    services: dict[str, object] = {"desktop_control": control}
    if tmp_path is not None:
        root = tmp_path / "ws"
        root.mkdir(exist_ok=True)
        services["execution"] = LocalExecution(Workspace(root))
    return services


# —— 工具定义与危险等级 ——


def test_desktop_tool_set_metadata() -> None:
    defs = {item.name: item for item in build_desktop_tools()}
    assert set(defs) == EXPECTED_TOOL_NAMES
    for definition in defs.values():
        assert definition.source == "desktop"
        assert definition.world == "desktop"
        assert definition.category == "desktop"
    assert defs["query_app_action"].danger is DangerLevel.READ
    assert defs["query_app_action"].concurrency_safe is True
    assert defs["app_control"].concurrency_safe is False
    assert defs["windows_control_mode"].always_confirm is True

    # windows_control_mode：仅 enter 为 DESTRUCTIVE，其余为 READ（但始终强制确认）。
    mode_danger = defs["windows_control_mode"].danger_when
    assert mode_danger is not None
    assert mode_danger({"action": "enter"}) is DangerLevel.DESTRUCTIVE
    assert mode_danger({"action": "exit"}) is DangerLevel.READ
    assert mode_danger({"action": "status"}) is DangerLevel.READ

    # app_control：按动作细化；未知动作 fail-safe 到 EXEC。
    action_danger = defs["app_control"].danger_when
    assert action_danger is not None
    assert action_danger({"action": "list_windows"}) is DangerLevel.READ
    assert action_danger({"action": "get_state"}) is DangerLevel.READ
    assert action_danger({"action": "screenshot"}) is DangerLevel.READ
    assert action_danger({"action": "focus_window"}) is DangerLevel.WRITE
    assert action_danger({"action": "move_window"}) is DangerLevel.WRITE
    assert action_danger({"action": "click"}) is DangerLevel.EXEC
    assert action_danger({"action": "type_text"}) is DangerLevel.EXEC
    assert action_danger({"action": "open_file"}) is DangerLevel.EXEC
    assert action_danger({"action": "no_such_action"}) is DangerLevel.EXEC
    assert action_danger({}) is DangerLevel.EXEC

    # 参数模型的必填集合
    assert set(AppControlArgs.model_json_schema()["required"]) == {"action"}
    assert set(QueryAppActionArgs.model_json_schema()["required"]) == {"query"}
    assert set(WindowsControlModeArgs.model_json_schema()["required"]) == {"action"}


# —— 控制模式状态机 ——


async def test_windows_control_mode_state_machine() -> None:
    control, _fake = _control()
    ctx = _ctx({"desktop_control": control}, session_id="sess-9")

    status = await windows_control_mode(ctx, WindowsControlModeArgs(action="status"))
    assert status.is_error is False
    assert "未开启" in status.content
    assert status.value is not None and status.value["control_mode"]["active"] is False

    entered = await windows_control_mode(
        ctx, WindowsControlModeArgs(action="enter", reason="帮我在记事本里写字")
    )
    assert entered.is_error is False
    assert "已进入桌面控制模式" in entered.content
    assert control.active is True
    state = control.state()
    assert state.session_id == "sess-9"
    assert state.reason == "帮我在记事本里写字"
    assert state.entered_at
    assert entered.action is not None and entered.action.status is ActionStatus.SUCCEEDED

    again = await windows_control_mode(
        ctx, WindowsControlModeArgs(action="enter", reason="另一个原因")
    )
    assert again.is_error is False
    assert again.value is not None and again.value["already_active"] is True
    assert "已处于桌面控制模式" in again.content
    # 已开启时保留首次记录，不被第二次原因覆盖。
    assert control.state().reason == "帮我在记事本里写字"

    status_active = await windows_control_mode(ctx, WindowsControlModeArgs(action="status"))
    assert "已开启" in status_active.content
    assert "帮我在记事本里写字" in status_active.content

    exited = await windows_control_mode(ctx, WindowsControlModeArgs(action="exit"))
    assert exited.is_error is False
    assert "已退出桌面控制模式" in exited.content
    assert exited.value is not None and exited.value["was_active"] is True
    assert control.active is False

    exited_again = await windows_control_mode(ctx, WindowsControlModeArgs(action="exit"))
    assert "未处于桌面控制模式" in exited_again.content
    assert exited_again.value is not None and exited_again.value["was_active"] is False


async def test_control_mode_without_service_returns_config_invalid() -> None:
    ctx = _ctx()
    for handler, args in (
        (windows_control_mode, WindowsControlModeArgs(action="enter")),
        (app_control, AppControlArgs(action="list_windows")),
    ):
        outcome = await handler(ctx, args)
        assert outcome.is_error is True
        assert outcome.code == str(ErrorCode.CONFIG_INVALID)
        assert "未装配桌面控制" in outcome.content


async def test_non_windows_platform_is_explicitly_unavailable() -> None:
    control, _fake = _control(platform="linux")
    assert control.available is False
    assert control.platform == "linux"
    ctx = _ctx({"desktop_control": control})

    entered = await windows_control_mode(ctx, WindowsControlModeArgs(action="enter"))
    assert entered.is_error is True
    assert entered.code == str(ErrorCode.CONFIG_INVALID)
    assert "仅在 Windows 上可用" in entered.content
    assert entered.value == {"available": False, "platform": "linux"}
    assert control.active is False

    listed = await app_control(ctx, AppControlArgs(action="list_windows"))
    assert listed.is_error is True
    assert listed.code == str(ErrorCode.CONFIG_INVALID)
    assert "仅在 Windows 上可用" in listed.content

    # 静态动作目录不依赖操作系统，仍可用。
    queried = await query_app_action(ctx, QueryAppActionArgs(query="窗口"))
    assert queried.is_error is False
    assert queried.value is not None and queried.value["count"] >= 1


# —— app_control ——


async def test_app_control_unknown_action_lists_available() -> None:
    control, _fake = _control()
    outcome = await app_control(_ctx({"desktop_control": control}), AppControlArgs(action="nope"))
    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "未知动作" in outcome.content
    assert outcome.value is not None and "list_windows" in outcome.value["available"]


async def test_app_control_requires_control_mode_for_side_effects() -> None:
    control, fake = _control()
    ctx = _ctx({"desktop_control": control})

    for action, params in (
        ("click", {"x": 10, "y": 20}),
        ("type_text", {"text": "hello"}),
        ("press_key", {"key": "enter"}),
        ("focus_window", {"window_id": 101}),
        ("open_file", {"target": "notepad.exe"}),
        ("screenshot", {}),
    ):
        outcome = await app_control(ctx, AppControlArgs(action=action, params=params))
        assert outcome.is_error is True, action
        assert outcome.code == str(ErrorCode.TOOL_DENIED), action
        assert "windows_control_mode" in outcome.content
        assert outcome.value is not None and outcome.value["requires_control_mode"] is True
    assert fake.calls == []

    # 只读动作无需控制模式。
    listed = await app_control(ctx, AppControlArgs(action="list_windows"))
    assert listed.is_error is False
    assert "记事本" in listed.content
    state = await app_control(ctx, AppControlArgs(action="get_state"))
    assert state.is_error is False
    assert "1920x1080" in state.content


async def test_readonly_actions_with_fake_backend() -> None:
    control, fake = _control()
    ctx = _ctx({"desktop_control": control})

    listed = await app_control(
        ctx, AppControlArgs(action="list_windows", params={"filter": "calc"})
    )
    assert listed.is_error is False
    assert "计算器" in listed.content
    assert "记事本" not in listed.content
    assert listed.value is not None and listed.value["count"] == 1

    empty = await app_control(
        ctx, AppControlArgs(action="list_windows", params={"filter": "不存在的窗口"})
    )
    assert empty.is_error is False
    assert empty.content == "没有匹配的可见窗口。"

    state = await app_control(ctx, AppControlArgs(action="get_state"))
    assert state.is_error is False
    assert "桌面控制模式：未开启" in state.content
    assert "屏幕：1920x1080" in state.content
    assert "鼠标：(10, 20)" in state.content
    assert "前台窗口" in state.content and "记事本" in state.content
    assert state.value is not None
    assert state.value["screen"] == {"width": 1920, "height": 1080}
    assert state.value["cursor"] == {"x": 10, "y": 20}
    assert fake.calls == []


async def test_window_actions_with_fake_backend() -> None:
    control, fake = _control()
    control.enter(session_id="s1")
    ctx = _ctx({"desktop_control": control})

    focused = await app_control(
        ctx, AppControlArgs(action="focus_window", params={"title": "计算器"})
    )
    assert focused.is_error is False
    assert "已切到前台" in focused.content
    assert ("focus_window", 202) in fake.calls
    assert focused.action is not None and focused.action.status is ActionStatus.SUCCEEDED

    fake.focus_ok = False
    mismatch = await app_control(
        ctx, AppControlArgs(action="focus_window", params={"window_id": 202})
    )
    assert mismatch.is_error is True
    assert mismatch.code == str(ErrorCode.TOOL_FAILED)
    assert "未将其置于前台" in mismatch.content
    assert mismatch.action is not None and mismatch.action.status is ActionStatus.MISMATCH

    moved = await app_control(
        ctx,
        AppControlArgs(
            action="move_window",
            params={"window_id": 101, "x": 50, "y": 60, "width": 500, "height": 400},
        ),
    )
    assert moved.is_error is False
    assert "已移动窗口" in moved.content
    assert "(50, 60)" in moved.content
    assert "500x400" in moved.content
    assert ("move_window", 101, 50, 60, 500, 400) in fake.calls

    opened = await app_control(
        ctx, AppControlArgs(action="open_file", params={"target": "C:/tmp/a.txt"})
    )
    assert opened.is_error is False
    assert "已请求系统打开" in opened.content
    assert ("open_target", "C:/tmp/a.txt") in fake.calls


async def test_input_actions_with_fake_backend() -> None:
    control, fake = _control()
    control.enter(session_id="s1")
    ctx = _ctx({"desktop_control": control})

    clicked = await app_control(
        ctx, AppControlArgs(action="click", params={"x": 120, "y": 240, "double": True})
    )
    assert clicked.is_error is False
    assert "双击" in clicked.content
    assert "(120, 240)" in clicked.content
    assert ("set_cursor_pos", 120, 240) in fake.calls
    assert ("click", "left", True) in fake.calls
    assert clicked.value is not None and clicked.value["cursor_x"] == 120

    right = await app_control(
        ctx,
        AppControlArgs(action="click", params={"x": 1, "y": 2, "button": "right"}),
    )
    assert right.is_error is False
    assert "右键" in right.content
    assert ("click", "right", False) in fake.calls

    scrolled = await app_control(ctx, AppControlArgs(action="scroll", params={"clicks": -3}))
    assert scrolled.is_error is False
    assert "向下" in scrolled.content
    assert ("scroll", -3) in fake.calls

    scrolled_at = await app_control(
        ctx, AppControlArgs(action="scroll", params={"clicks": 2, "x": 5, "y": 6})
    )
    assert scrolled_at.is_error is False
    assert "(5, 6)" in scrolled_at.content
    assert fake.cursor == (5, 6)

    secret = "hunter2-秘密"
    typed = await app_control(ctx, AppControlArgs(action="type_text", params={"text": secret}))
    assert typed.is_error is False
    assert typed.content == f"已向当前焦点窗口输入 {len(secret)} 个字符（内容不回显）。"
    assert secret not in typed.content
    assert ("send_text", secret) in fake.calls
    assert typed.value == {"chars": len(secret)}

    keyed = await app_control(
        ctx,
        AppControlArgs(action="press_key", params={"key": "ctrl+shift+s"}),
    )
    assert keyed.is_error is False
    assert "ctrl+shift+s" in keyed.content or "shift+ctrl+s" in keyed.content
    assert ("send_key", "s", ("ctrl", "shift")) in fake.calls


def _read_png(path_str: str) -> Path:
    """同步读取截图文件，校验 PNG 头并返回路径（避免在 async 测试里直接做阻塞 IO）。"""
    path = Path(path_str)
    assert path.exists()
    assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    return path


async def test_screenshot_saves_png_and_attaches_image(tmp_path: Path) -> None:
    control, fake = _control()
    control.enter(session_id="s1")
    ctx = _ctx(_services(control, tmp_path))

    outcome = await app_control(ctx, AppControlArgs(action="screenshot"))
    assert outcome.is_error is False, outcome.content
    assert len(outcome.images) == 1
    assert outcome.value is not None
    path = _read_png(str(outcome.value["absolute_path"]))
    assert outcome.images[0].path == str(path)
    assert outcome.images[0].media_type == "image/png"
    assert outcome.value["width"] == 1920
    assert outcome.value["height"] == 1080
    assert fake.calls[-1] == ("capture", 0, 0, 1920, 1080)


async def test_screenshot_window_crops_to_window_rect(tmp_path: Path) -> None:
    control, fake = _control()
    control.enter(session_id="s1")
    ctx = _ctx(_services(control, tmp_path))

    outcome = await app_control(
        ctx, AppControlArgs(action="screenshot", params={"title": "计算器"})
    )
    assert outcome.is_error is False, outcome.content
    assert fake.calls[-1] == ("capture", 500, 200, 300, 420)
    assert outcome.value is not None
    assert outcome.value["width"] == 300
    assert outcome.value["height"] == 420
    assert "计算器" in outcome.content
    assert outcome.images and "计算器" in outcome.images[0].caption
    saved = _read_png(str(outcome.value["absolute_path"]))
    assert saved.parent.name == "screenshots"


async def test_screenshot_without_execution_is_config_invalid() -> None:
    control, _fake = _control()
    control.enter(session_id="s1")
    ctx = _ctx({"desktop_control": control})
    outcome = await app_control(ctx, AppControlArgs(action="screenshot"))
    assert outcome.is_error is True
    assert outcome.code == str(ErrorCode.CONFIG_INVALID)
    assert "执行环境不可用" in outcome.content


async def test_invalid_arguments_map_to_tool_invalid_arguments() -> None:
    control, fake = _control()
    control.enter(session_id="s1")
    ctx = _ctx({"desktop_control": control})

    bad_coord = await app_control(ctx, AppControlArgs(action="click", params={"x": 10**6, "y": 0}))
    assert bad_coord.is_error is True
    assert bad_coord.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert bad_coord.action is not None and bad_coord.action.status is ActionStatus.FAILED

    zero_scroll = await app_control(ctx, AppControlArgs(action="scroll", params={"clicks": 0}))
    assert zero_scroll.is_error is True
    assert zero_scroll.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)

    missing_text = await app_control(ctx, AppControlArgs(action="type_text", params={}))
    assert missing_text.is_error is True
    assert missing_text.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)

    bad_size = await app_control(
        ctx,
        AppControlArgs(
            action="move_window",
            params={"window_id": 101, "x": 0, "y": 0, "width": 1, "height": 1},
        ),
    )
    assert bad_size.is_error is True
    assert bad_size.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)

    unknown_window = await app_control(
        ctx, AppControlArgs(action="focus_window", params={"window_id": 99999})
    )
    assert unknown_window.is_error is True
    assert unknown_window.code == str(ErrorCode.TOOL_FAILED)
    assert "未找到窗口" in unknown_window.content

    # 参数错误发生在任何后端调用之前。
    assert not any(
        call[0] in {"click", "scroll", "send_text", "focus_window"} for call in fake.calls
    )


# —— query_app_action ——


async def test_query_app_action_matches_and_groups() -> None:
    ctx = _ctx()
    exact = await query_app_action(ctx, QueryAppActionArgs(query="click"))
    assert exact.is_error is False
    assert exact.value is not None
    names = [item["name"] for item in exact.value["matches"]]
    assert names[0] == "click"
    assert "screenshot" in exact.content or "click" in exact.content

    grouped = await query_app_action(ctx, QueryAppActionArgs(query="窗口", group="window"))
    assert grouped.is_error is False
    assert grouped.value is not None
    assert grouped.value["matches"]
    assert all(item["group"] == "window" for item in grouped.value["matches"])
    for item in grouped.value["matches"]:
        assert set(item) == {
            "name",
            "group",
            "summary",
            "params",
            "notes",
            "requires_control_mode",
            "danger",
        }

    limited = await query_app_action(ctx, QueryAppActionArgs(query="窗口", limit=1))
    assert limited.value is not None and len(limited.value["matches"]) == 1

    bad_group = await query_app_action(ctx, QueryAppActionArgs(query="窗口", group="nope"))
    assert bad_group.is_error is True
    assert bad_group.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "未知分组" in bad_group.content

    none = await query_app_action(ctx, QueryAppActionArgs(query="zzzz-not-a-thing"))
    assert none.is_error is False
    assert none.value is not None and none.value["count"] == 0
    assert "未找到" in none.content
    assert "list_windows" in none.content


# —— 控制器与纯函数 ——


def test_key_normalization_and_resolution() -> None:
    assert normalize_key_combo("ctrl+c") == ("c", ("ctrl",))
    assert normalize_key_combo("ENTER") == ("enter", ())
    assert normalize_key_combo("c", ["control"]) == ("c", ("ctrl",))
    assert normalize_key_combo("v", ["command", "shift", "cmd"]) == ("v", ("win", "shift"))
    with pytest.raises(DesktopError) as excinfo:
        normalize_key_combo("ctrl+")
    assert excinfo.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    with pytest.raises(DesktopError):
        normalize_key_combo("no_such_key")
    with pytest.raises(DesktopError):
        normalize_key_combo("a", ["hyper"])

    assert resolve_key("f5") == ((), 0x74)
    assert resolve_key("a") == ((), ord("A"))
    assert resolve_key("ctrl+s") == ((0x11,), ord("S"))
    assert resolve_key("enter") == ((), 0x0D)
    assert resolve_key("-") == ((), 0xBD)


def test_encode_png_and_validation() -> None:
    png_one = encode_png(1, 1, bytes([30, 20, 10, 255]))
    assert png_one.startswith(b"\x89PNG\r\n\x1a\n")
    assert b"IHDR" in png_one and b"IDAT" in png_one and b"IEND" in png_one
    png_wide = encode_png(3, 2, bytes([0, 0, 255, 255]) * 6)
    assert png_wide.startswith(b"\x89PNG\r\n\x1a\n")

    with pytest.raises(DesktopError):
        encode_png(0, 1, b"")
    with pytest.raises(DesktopError):
        encode_png(2, 2, b"\x00" * 4)


def test_controller_window_resolution_and_validation() -> None:
    fake = _FakeBackend(_windows())
    controller = DesktopController(platform="win32", backend=fake)

    assert controller.supported is True
    assert [info.window_id for info in controller.list_windows(limit=1)] == [101]
    assert [info.window_id for info in controller.list_windows(filter_text="calc")] == [202]

    with pytest.raises(DesktopError) as excinfo:
        controller.resolve_window(window_id=101, title="x")
    assert excinfo.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    with pytest.raises(DesktopError):
        controller.resolve_window()

    with pytest.raises(DesktopError) as not_found:
        controller.resolve_window(title="不存在的标题")
    assert not_found.value.code is ErrorCode.TOOL_FAILED
    assert "未找到" in not_found.value.message

    twin_backend = _FakeBackend(
        [
            WindowInfo(window_id=1, title="文档 A", process="a.exe", pid=1),
            WindowInfo(window_id=2, title="文档 B", process="b.exe", pid=2),
        ]
    )
    twin = DesktopController(platform="win32", backend=twin_backend)
    with pytest.raises(DesktopError) as duplicate:
        twin.resolve_window(title="文档")
    assert duplicate.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "匹配到" in duplicate.value.message

    # 精确标题优先于子串匹配：标题完全等于「文档 A」时不再歧义。
    assert twin.resolve_window(title="文档 A").window_id == 1

    with pytest.raises(DesktopError):
        controller.click(1, 2, button="side")
    with pytest.raises(DesktopError):
        controller.scroll(1, x=10)
    with pytest.raises(DesktopError):
        controller.scroll(999)
    with pytest.raises(DesktopError):
        controller.type_text("")
    with pytest.raises(DesktopError):
        controller.open_file("   ")
    assert controller.type_text("abc") == 3
    assert controller.press_key("ctrl+c") == ("c", ("ctrl",))

    # 聚焦结果保留窗口信息与是否到前台
    result = controller.focus_window(window_id=202)
    assert result.window.window_id == 202
    assert result.focused is True


def test_controller_unsupported_platform_raises_unavailable() -> None:
    controller = DesktopController(platform="linux")
    assert controller.supported is False
    with pytest.raises(DesktopError) as excinfo:
        controller.list_windows()
    assert excinfo.value.code is ErrorCode.CONFIG_INVALID
    assert "仅在 Windows 上可用" in excinfo.value.message


def test_control_mode_state_snapshot() -> None:
    control, _fake = _control()
    state = control.state()
    assert isinstance(state, ControlModeState)
    assert state.active is False
    assert state.platform == "win32"
    assert state.available is True
    assert state.as_dict() == {
        "active": False,
        "session_id": None,
        "reason": "",
        "entered_at": "",
        "platform": "win32",
        "available": True,
    }


async def test_actions_publish_trajectory_events_for_pet_visualization() -> None:
    """执行成功后往轨迹总线发事件：真实坐标/窗口矩形/输入预览（工具回执仍不回显文本）。"""
    from universal_agent.kernel.trajectory import default_bus

    control, _fake = _control()
    control.enter(session_id="s-trace")
    ctx = ToolContext(
        session_id="s-trace", turn=2, step=5, services={"desktop_control": control}
    )
    since = default_bus.last_seq

    click = await app_control(ctx, AppControlArgs(action="click", params={"x": 120, "y": 240}))
    assert click.is_error is False
    scroll = await app_control(
        ctx, AppControlArgs(action="scroll", params={"clicks": 3, "x": 5, "y": 6})
    )
    assert scroll.is_error is False
    secret = "很长的输入" * 40
    typed = await app_control(ctx, AppControlArgs(action="type_text", params={"text": secret}))
    assert typed.is_error is False and secret not in typed.content
    keyed = await app_control(
        ctx, AppControlArgs(action="press_key", params={"key": "ctrl+s"})
    )
    assert keyed.is_error is False
    focused = await app_control(
        ctx, AppControlArgs(action="focus_window", params={"window_id": 101})
    )
    assert focused.is_error is False
    opened = await app_control(
        ctx, AppControlArgs(action="open_file", params={"target": "C:/tmp/report.txt"})
    )
    assert opened.is_error is False

    rows = default_bus.recent(since, session_id="s-trace", limit=20)
    by_kind = {row["kind"]: row for row in rows}
    assert set(by_kind) == {"click", "scroll", "type", "press_key", "focus_window", "open_file"}
    assert all(row["session_id"] == "s-trace" for row in rows)
    assert all((row["turn"], row["step"], row["source"]) == (2, 5, "desktop") for row in rows)

    assert by_kind["click"]["payload"] == {"x": 120, "y": 240, "button": "left", "double": False}
    assert by_kind["scroll"]["payload"] == {"clicks": 3, "x": 5, "y": 6}
    typed_payload = by_kind["type"]["payload"]
    assert typed_payload["chars"] == len(secret)
    assert len(typed_payload["text"]) == 120 and secret.startswith(typed_payload["text"])
    assert set(by_kind["press_key"]["payload"]) == {"key", "modifiers", "combo"}
    assert by_kind["focus_window"]["payload"] == {
        "window_id": 101,
        "title": "记事本 - 草稿.txt",
        "x": 100,
        "y": 80,
        "width": 400,
        "height": 300,
    }
    assert by_kind["open_file"]["payload"] == {"target": "C:/tmp/report.txt"}


async def test_actions_do_not_publish_trajectory_when_denied() -> None:
    from universal_agent.kernel.trajectory import default_bus

    control, _fake = _control()
    ctx = ToolContext(session_id="s-denied", turn=1, step=1, services={"desktop_control": control})
    since = default_bus.last_seq
    denied = await app_control(ctx, AppControlArgs(action="click", params={"x": 1, "y": 2}))
    assert denied.is_error is True
    assert default_bus.recent(since, session_id="s-denied") == []


async def test_focus_window_that_did_not_focus_publishes_nothing() -> None:
    from universal_agent.kernel.trajectory import default_bus

    control, fake = _control()
    control.enter(session_id="s-nofocus")
    fake.focus_ok = False
    ctx = ToolContext(
        session_id="s-nofocus", turn=1, step=1, services={"desktop_control": control}
    )
    since = default_bus.last_seq
    mismatch = await app_control(
        ctx, AppControlArgs(action="focus_window", params={"window_id": 202})
    )
    assert mismatch.is_error is True
    assert default_bus.recent(since, session_id="s-nofocus") == []
