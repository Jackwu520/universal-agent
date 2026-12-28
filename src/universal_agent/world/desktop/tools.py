"""模型可见的 Windows 桌面控制工具：`app_control` / `query_app_action` / `windows_control_mode`。

安全约定：
- 桌面控制是强副作用能力：进入控制模式（`windows_control_mode(action="enter")`）
  声明 DESTRUCTIVE 且每次强制确认；进入之后才允许 `app_control` 的输入、点击、
  窗口切换、打开与截屏动作，任务结束用 `exit` 交还控制。
- 只读观察（`list_windows` / `get_state` / `query_app_action`）无需进入控制模式。
- `type_text` 输入内容**不回显**（可能是密码/验证码），只回字数。
- 非 Windows 平台工具照常注册，但 `app_control` 与 `windows_control_mode`
  调用时返回明确的不可用错误（CONFIG_INVALID），不做假成功。
- 生命周期与 OS 调用都在 controller.py；这里只做参数校验、模式门与结果呈现。
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.kernel.fs import store_content_addressed
from universal_agent.kernel.trajectory import publish_trajectory
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.execution.local import LocalExecution
from universal_agent.tool.types import (
    ActionResult,
    ActionStatus,
    ToolContext,
    ToolDefinition,
    ToolError,
    ToolImage,
    ToolOutcome,
)
from universal_agent.world.desktop.controller import (
    MAX_COORD,
    MAX_KEY_CHARS,
    MAX_OPEN_TARGET_CHARS,
    MAX_SCROLL_CLICKS,
    MAX_TYPE_CHARS,
    MAX_WINDOW_LIMIT,
    MAX_WINDOW_SIZE,
    MIN_WINDOW_SIZE,
    DesktopControl,
    DesktopError,
    WindowInfo,
    clip_target,
)

SCREENSHOT_DIR_REL = ".ua/screenshots"
MAX_SCREENSHOT_BYTES = 24 * 1024 * 1024
_MAX_HWND = 2**63 - 1


@dataclass(frozen=True, slots=True)
class DesktopActionSpec:
    """一条 `app_control` 动作的说明（也是 `query_app_action` 的数据源）。"""

    name: str
    group: str
    summary: str
    params: str
    notes: str
    requires_mode: bool
    danger: DangerLevel


# 动作注册表：名称、分组、摘要、参数说明、注意事项、是否需要控制模式、危险等级。
_ACTIONS: tuple[DesktopActionSpec, ...] = (
    DesktopActionSpec(
        name="list_windows",
        group="window",
        summary="列出当前可见的顶层窗口（按前后顺序，含标题、进程、位置与尺寸）",
        params="filter?（标题/进程子串）；limit?（1–50，默认 20）",
        notes="只读，无需进入控制模式",
        requires_mode=False,
        danger=DangerLevel.READ,
    ),
    DesktopActionSpec(
        name="focus_window",
        group="window",
        summary="把指定窗口切到前台（最小化时先恢复）",
        params="window_id 或 title（标题子串，需唯一）",
        notes="需已进入控制模式；切换后会检查是否真的到了前台，未到前台会如实报 MISMATCH",
        requires_mode=True,
        danger=DangerLevel.WRITE,
    ),
    DesktopActionSpec(
        name="move_window",
        group="window",
        summary="移动并缩放指定窗口到屏幕坐标 (x, y) 与宽高",
        params="window_id 或 title；x、y（整数）；width、height（100–10000）",
        notes="需已进入控制模式",
        requires_mode=True,
        danger=DangerLevel.WRITE,
    ),
    DesktopActionSpec(
        name="open_file",
        group="app",
        summary="用系统默认方式打开文件、应用或 URL（等价于双击）",
        params="target（文件路径/应用名/URL，≤1000 字符）",
        notes="需已进入控制模式；会启动外部程序（EXEC 级）",
        requires_mode=True,
        danger=DangerLevel.EXEC,
    ),
    DesktopActionSpec(
        name="click",
        group="input",
        summary="把鼠标移到屏幕坐标 (x, y) 并点击（左/右/中键，可双击）",
        params="x、y（整数）；button?（left/right/middle，默认 left）；double?（默认 false）",
        notes="需已进入控制模式",
        requires_mode=True,
        danger=DangerLevel.EXEC,
    ),
    DesktopActionSpec(
        name="scroll",
        group="input",
        summary="在当前位置（或指定坐标）上下滚动鼠标滚轮",
        params="clicks（非零整数，正=向上、负=向下，绝对值 ≤50）；x?、y?（同时提供或省略）",
        notes="需已进入控制模式",
        requires_mode=True,
        danger=DangerLevel.EXEC,
    ),
    DesktopActionSpec(
        name="type_text",
        group="input",
        summary="向当前焦点窗口键入一段文本（Unicode；内容不回显）",
        params="text（1–2000 字符）",
        notes="需已进入控制模式；输入内容不会出现在结果或日志里",
        requires_mode=True,
        danger=DangerLevel.EXEC,
    ),
    DesktopActionSpec(
        name="press_key",
        group="input",
        summary="向当前焦点窗口发送按键或快捷键（如 enter、f5、ctrl+c）",
        params="key（字母/数字/名称键，或 ctrl+c 形式）；modifiers?（ctrl/shift/alt/win 列表）",
        notes="需已进入控制模式",
        requires_mode=True,
        danger=DangerLevel.EXEC,
    ),
    DesktopActionSpec(
        name="screenshot",
        group="screen",
        summary="截取整个屏幕或指定窗口，返回 PNG 图片并附在结果里给你看",
        params="window_id? 或 title?（都省略=整个屏幕）",
        notes="需已进入控制模式；只读取屏幕像素，不改变窗口状态",
        requires_mode=True,
        danger=DangerLevel.READ,
    ),
    DesktopActionSpec(
        name="get_state",
        group="state",
        summary="查看桌面控制模式状态、屏幕尺寸、鼠标位置与前台窗口",
        params="无",
        notes="只读，无需进入控制模式",
        requires_mode=False,
        danger=DangerLevel.READ,
    ),
)

_ACTION_BY_NAME: dict[str, DesktopActionSpec] = {spec.name: spec for spec in _ACTIONS}
_ACTION_GROUPS = ("window", "input", "screen", "app", "state")
_ACTION_GROUP_LABELS = {
    "window": "窗口",
    "input": "输入",
    "screen": "截屏",
    "app": "打开",
    "state": "状态",
}

ActionHandler = Callable[
    [ToolContext, DesktopControl, dict[str, JsonValue]], Awaitable[ToolOutcome]
]


# —— 参数模型 ——


class QueryAppActionArgs(BaseModel):
    query: str = Field(
        min_length=1,
        max_length=100,
        description="要查找的动作关键词（如 窗口、点击、截图、focus）",
    )
    group: str = Field(
        default="",
        max_length=20,
        description="可选分组过滤：window / input / screen / app / state；留空=全部",
    )
    limit: int = Field(default=8, ge=1, le=20, description="最多返回条数（1–20，默认 8）")


class AppControlArgs(BaseModel):
    action: str = Field(
        min_length=1,
        max_length=40,
        description="动作名（先用 query_app_action 查询动作与参数）",
    )
    params: dict[str, JsonValue] | None = Field(
        default=None,
        description="动作参数对象（键名与含义见 query_app_action 返回的 params）",
    )


class WindowsControlModeArgs(BaseModel):
    action: Literal["enter", "exit", "status"] = Field(
        description=(
            "enter=进入桌面控制模式（DESTRUCTIVE，每次强制确认）；"
            "exit=退出并交还控制；status=查看当前状态"
        )
    )
    reason: str = Field(
        default="",
        max_length=200,
        description="进入控制模式时的一句话原因（展示在确认框里）",
    )


# —— 小工具 ——


def _preflight(ctx: ToolContext) -> DesktopControl | ToolOutcome:
    service = ctx.optional("desktop_control", DesktopControl)
    if service is None:
        return ToolOutcome(
            content="桌面控制服务不可用（当前运行时未装配桌面控制）。",
            is_error=True,
            code=str(ErrorCode.CONFIG_INVALID),
            value={"available": False},
        )
    return service


def _unavailable_outcome(service: DesktopControl) -> ToolOutcome:
    return ToolOutcome(
        content=f"Windows 桌面控制仅在 Windows 上可用（当前平台：{service.platform}）。",
        is_error=True,
        code=str(ErrorCode.CONFIG_INVALID),
        value={"available": False, "platform": service.platform},
    )


def _error_outcome(
    action: str,
    message: str,
    *,
    code: ErrorCode,
    target: str | None = None,
) -> ToolOutcome:
    return ToolOutcome(
        content=message,
        is_error=True,
        code=str(code),
        value={"action": action},
        action=ActionResult(status=ActionStatus.FAILED, target=target, detail=message[:200]),
    )


def _require_int(params: dict[str, JsonValue], key: str, *, minimum: int, maximum: int) -> int:
    value = params.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"参数 {key} 必须是整数。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
    if not (minimum <= value <= maximum):
        raise ToolError(
            f"参数 {key} 超出范围（{minimum}–{maximum}）：{value}。",
            code=ErrorCode.TOOL_INVALID_ARGUMENTS,
        )
    return value


def _optional_int(
    params: dict[str, JsonValue], key: str, *, minimum: int, maximum: int
) -> int | None:
    if params.get(key) is None:
        return None
    return _require_int(params, key, minimum=minimum, maximum=maximum)


def _optional_str(params: dict[str, JsonValue], key: str, *, max_len: int = 200) -> str:
    value = params.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ToolError(f"参数 {key} 必须是字符串。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
    text = value.strip()
    if len(text) > max_len:
        raise ToolError(
            f"参数 {key} 过长（最多 {max_len} 字符）。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
        )
    return text


def _require_str(params: dict[str, JsonValue], key: str, *, max_len: int) -> str:
    text = _optional_str(params, key, max_len=max_len)
    if not text:
        raise ToolError(f"参数 {key} 不能为空。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
    return text


def _require_text(params: dict[str, JsonValue], key: str, *, max_len: int) -> str:
    """原样取文本（不 strip：键入的空白字符也是内容的一部分）。"""
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise ToolError(f"参数 {key} 必须是非空字符串。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
    if len(value) > max_len:
        raise ToolError(
            f"参数 {key} 过长（最多 {max_len} 字符）。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
        )
    return value


def _optional_bool(params: dict[str, JsonValue], key: str) -> bool:
    value = params.get(key)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ToolError(
            f"参数 {key} 必须是布尔值（true/false）。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
        )
    return value


def _optional_modifiers(params: dict[str, JsonValue], *, max_items: int = 4) -> list[str]:
    value = params.get("modifiers")
    if value is None:
        return []
    if not isinstance(value, list):
        raise ToolError("参数 modifiers 必须是字符串列表。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
    if len(value) > max_items:
        raise ToolError(
            f"参数 modifiers 最多 {max_items} 项。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
        )
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ToolError(
                "参数 modifiers 的每一项都必须是字符串。", code=ErrorCode.TOOL_INVALID_ARGUMENTS
            )
        result.append(item)
    return result


def _window_selector(params: dict[str, JsonValue]) -> tuple[int | None, str]:
    window_id = _optional_int(params, "window_id", minimum=1, maximum=_MAX_HWND)
    title = _optional_str(params, "title", max_len=200)
    return window_id, title


def _window_line(info: WindowInfo) -> str:
    minimized = "（最小化）" if info.minimized else ""
    process = info.process or "未知进程"
    return (
        f"- [{info.window_id}] 「{info.title}」— {process}（pid {info.pid}）"
        f" @ ({info.x}, {info.y}) {info.width}x{info.height}{minimized}"
    )


def _save_png(workspace_root: Path, data: bytes) -> tuple[str, str]:
    """把截图 PNG 存到工作区 `.ua/screenshots/`（内容哈希命名），返回 (相对, 绝对) 路径。"""
    if len(data) > MAX_SCREENSHOT_BYTES:
        raise DesktopError(
            f"截图文件过大（{len(data)} 字节，上限 {MAX_SCREENSHOT_BYTES} 字节），未保存。",
            code=ErrorCode.TOOL_FAILED,
        )
    directory = (workspace_root / SCREENSHOT_DIR_REL).resolve()

    def _boundary(path: Path) -> DesktopError:
        return DesktopError(f"拒绝写入越界路径：{path}", code=ErrorCode.TOOL_FAILED)

    target, _ = store_content_addressed(
        directory, data, prefix="desktop", suffix=".png", boundary_error=_boundary
    )
    return f"{SCREENSHOT_DIR_REL}/{target.name}", str(target)


# —— 轨迹发射（桌宠可视化）——


def _trace(ctx: ToolContext, kind: str, **payload: JsonValue) -> None:
    """把一次**已经执行**的真实桌面动作送到轨迹总线。

    只是旁路广播：失败（总线异常/无监听方）不能影响工具本身的结果。
    文本类内容由调用方裁剪后传入（`type_text` 的明文上限见 `_TRACE_TEXT_LIMIT`）。
    """
    with contextlib.suppress(Exception):
        publish_trajectory(
            kind,
            dict(payload),
            session_id=ctx.session_id,
            turn=ctx.turn,
            step=ctx.step,
            source="desktop",
        )


# 轨迹里展示的输入文本上限：够桌宠"逐字写"一遍，又不至于把长文塞进 SSE。
_TRACE_TEXT_LIMIT = 120


# —— app_control 动作处理器 ——


async def _action_list_windows(
    ctx: ToolContext, control: DesktopControl, params: dict[str, JsonValue]
) -> ToolOutcome:
    del ctx
    filter_text = _optional_str(params, "filter", max_len=100)
    limit = _optional_int(params, "limit", minimum=1, maximum=MAX_WINDOW_LIMIT)
    windows = await asyncio.to_thread(
        control.controller.list_windows,
        filter_text=filter_text,
        limit=20 if limit is None else limit,
    )
    if not windows:
        content = "没有匹配的可见窗口。"
    else:
        lines = [f"可见窗口 {len(windows)} 个（按前后顺序）："]
        lines.extend(_window_line(info) for info in windows)
        content = "\n".join(lines)
    return ToolOutcome(
        content=content,
        value={"count": len(windows), "windows": [info.as_dict() for info in windows]},
    )


async def _action_get_state(
    ctx: ToolContext, control: DesktopControl, params: dict[str, JsonValue]
) -> ToolOutcome:
    del ctx, params
    desktop = await asyncio.to_thread(control.controller.get_state)
    mode = control.state()
    if mode.active:
        mode_line = (
            f"桌面控制模式：已开启（会话 {mode.session_id or '未知'}，"
            f"原因：{mode.reason or '未说明'}）"
        )
    else:
        mode_line = "桌面控制模式：未开启"
    foreground = _window_line(desktop.foreground) if desktop.foreground is not None else "无"
    content = "\n".join(
        [
            mode_line,
            f"平台：{mode.platform}（{'可用' if mode.available else '不可用'}）",
            f"屏幕：{desktop.screen_width}x{desktop.screen_height}",
            f"鼠标：({desktop.cursor_x}, {desktop.cursor_y})",
            f"前台窗口：{foreground}",
        ]
    )
    return ToolOutcome(
        content=content,
        value={
            "control_mode": mode.as_dict(),
            "screen": {"width": desktop.screen_width, "height": desktop.screen_height},
            "cursor": {"x": desktop.cursor_x, "y": desktop.cursor_y},
            "foreground": desktop.foreground.as_dict() if desktop.foreground is not None else None,
        },
    )


async def _action_focus_window(
    ctx: ToolContext, control: DesktopControl, params: dict[str, JsonValue]
) -> ToolOutcome:
    window_id, title = _window_selector(params)
    result = await asyncio.to_thread(
        control.controller.focus_window, window_id=window_id, title=title
    )
    info = result.window
    if result.focused:
        _trace(
            ctx,
            "focus_window",
            window_id=info.window_id,
            title=info.title,
            x=info.x,
            y=info.y,
            width=info.width,
            height=info.height,
        )
    if not result.focused:
        return ToolOutcome(
            content=(
                f"已尝试把窗口「{info.title}」（{info.window_id}）切到前台，但系统未将其置于前台"
                "（可能被系统焦点抢占策略拦下）。请确认窗口未最小化/未锁定，或稍后重试。"
            ),
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
            action=ActionResult(
                status=ActionStatus.MISMATCH,
                target=info.title,
                observed={"focused": False, "window_id": info.window_id},
                detail="前台窗口未切换",
            ),
            value={"focused": False, "window": info.as_dict()},
        )
    return ToolOutcome(
        content=f"已切到前台：{_window_line(info)}。",
        action=ActionResult(
            status=ActionStatus.SUCCEEDED,
            target=info.title,
            observed={"focused": True, "window_id": info.window_id},
        ),
        value={"focused": True, "window": info.as_dict()},
    )


async def _action_move_window(
    ctx: ToolContext, control: DesktopControl, params: dict[str, JsonValue]
) -> ToolOutcome:
    del ctx
    window_id, title = _window_selector(params)
    x = _require_int(params, "x", minimum=-MAX_COORD, maximum=MAX_COORD)
    y = _require_int(params, "y", minimum=-MAX_COORD, maximum=MAX_COORD)
    width = _require_int(params, "width", minimum=MIN_WINDOW_SIZE, maximum=MAX_WINDOW_SIZE)
    height = _require_int(params, "height", minimum=MIN_WINDOW_SIZE, maximum=MAX_WINDOW_SIZE)
    info = await asyncio.to_thread(
        control.controller.move_window,
        window_id=window_id,
        title=title,
        x=x,
        y=y,
        width=width,
        height=height,
    )
    return ToolOutcome(
        content=(
            f"已移动窗口「{info.title}」（{info.window_id}）到 ({info.x}, {info.y})，"
            f"尺寸 {info.width}x{info.height}。"
        ),
        action=ActionResult(
            status=ActionStatus.SUCCEEDED,
            target=info.title,
            observed=info.as_dict(),
        ),
        value={"window": info.as_dict()},
    )


async def _action_open_file(
    ctx: ToolContext, control: DesktopControl, params: dict[str, JsonValue]
) -> ToolOutcome:
    target = _require_str(params, "target", max_len=MAX_OPEN_TARGET_CHARS)
    await asyncio.to_thread(control.controller.open_file, target)
    clipped = clip_target(target)
    _trace(ctx, "open_file", target=clipped)
    return ToolOutcome(
        content=f"已请求系统打开：{clipped}。",
        action=ActionResult(status=ActionStatus.SUCCEEDED, target=clipped),
        value={"target": clipped},
    )


async def _action_click(
    ctx: ToolContext, control: DesktopControl, params: dict[str, JsonValue]
) -> ToolOutcome:
    x = _require_int(params, "x", minimum=-MAX_COORD, maximum=MAX_COORD)
    y = _require_int(params, "y", minimum=-MAX_COORD, maximum=MAX_COORD)
    button = _optional_str(params, "button", max_len=10).lower() or "left"
    double = _optional_bool(params, "double")
    cursor_x, cursor_y = await asyncio.to_thread(
        control.controller.click, x, y, button=button, double=double
    )
    _trace(ctx, "click", x=x, y=y, button=button, double=double)
    verb = "双击" if double else "点击"
    label = {"left": "左键", "right": "右键", "middle": "中键"}.get(button, button)
    return ToolOutcome(
        content=(
            f"已{verb}屏幕坐标 ({x}, {y})（{label}）；当前鼠标位置：({cursor_x}, {cursor_y})。"
        ),
        action=ActionResult(
            status=ActionStatus.SUCCEEDED,
            target=f"({x}, {y})",
            observed={"cursor_x": cursor_x, "cursor_y": cursor_y},
        ),
        value={
            "x": x,
            "y": y,
            "button": button,
            "double": double,
            "cursor_x": cursor_x,
            "cursor_y": cursor_y,
        },
    )


async def _action_scroll(
    ctx: ToolContext, control: DesktopControl, params: dict[str, JsonValue]
) -> ToolOutcome:
    clicks = _require_int(params, "clicks", minimum=-MAX_SCROLL_CLICKS, maximum=MAX_SCROLL_CLICKS)
    if clicks == 0:
        raise ToolError("参数 clicks 不能为 0。", code=ErrorCode.TOOL_INVALID_ARGUMENTS)
    x = _optional_int(params, "x", minimum=-MAX_COORD, maximum=MAX_COORD)
    y = _optional_int(params, "y", minimum=-MAX_COORD, maximum=MAX_COORD)
    await asyncio.to_thread(control.controller.scroll, clicks, x=x, y=y)
    _trace(ctx, "scroll", clicks=clicks, x=x, y=y)
    direction = "向上" if clicks > 0 else "向下"
    where = f"位置 ({x}, {y})" if x is not None and y is not None else "当前位置"
    return ToolOutcome(
        content=f"已在{where}{direction}滚动鼠标滚轮 {abs(clicks)} 格。",
        action=ActionResult(
            status=ActionStatus.SUCCEEDED, target=where, observed={"clicks": clicks}
        ),
        value={"clicks": clicks},
    )


async def _action_type_text(
    ctx: ToolContext, control: DesktopControl, params: dict[str, JsonValue]
) -> ToolOutcome:
    text = _require_text(params, "text", max_len=MAX_TYPE_CHARS)
    chars = await asyncio.to_thread(control.controller.type_text, text)
    # 工具回执仍不回显内容（防密码/验证码进模型上下文）；轨迹是给本机用户的
    # 可视化旁路，只带裁剪后的前 120 字符。
    _trace(ctx, "type", text=text[:_TRACE_TEXT_LIMIT], chars=chars)
    return ToolOutcome(
        content=f"已向当前焦点窗口输入 {chars} 个字符（内容不回显）。",
        action=ActionResult(
            status=ActionStatus.SUCCEEDED,
            target="焦点窗口",
            observed={"chars": chars},
        ),
        value={"chars": chars},
    )


async def _action_press_key(
    ctx: ToolContext, control: DesktopControl, params: dict[str, JsonValue]
) -> ToolOutcome:
    key = _require_str(params, "key", max_len=MAX_KEY_CHARS)
    modifiers = _optional_modifiers(params)
    key_name, mod_names = await asyncio.to_thread(control.controller.press_key, key, modifiers)
    combo = "+".join([*mod_names, key_name])
    _trace(ctx, "press_key", key=key_name, modifiers=list(mod_names), combo=combo)
    return ToolOutcome(
        content=f"已发送按键：{combo}。",
        action=ActionResult(status=ActionStatus.SUCCEEDED, target=combo),
        value={"key": key_name, "modifiers": list(mod_names)},
    )


async def _action_screenshot(
    ctx: ToolContext, control: DesktopControl, params: dict[str, JsonValue]
) -> ToolOutcome:
    window_id, title = _window_selector(params)
    execution = ctx.optional("execution", LocalExecution)
    if execution is None:
        return _error_outcome(
            "screenshot",
            "执行环境不可用，无法确定截图保存位置。",
            code=ErrorCode.CONFIG_INVALID,
        )
    try:
        capture = await asyncio.to_thread(
            control.controller.screenshot, window_id=window_id, title=title
        )
    except DesktopError as exc:
        return _error_outcome("screenshot", exc.message, code=exc.code)
    try:
        rel_path, absolute_path = _save_png(execution.workspace.root, capture.png)
    except DesktopError as exc:
        return _error_outcome("screenshot", exc.message, code=exc.code)
    except OSError as exc:
        return _error_outcome("screenshot", f"保存截图失败：{exc}", code=ErrorCode.TOOL_FAILED)
    if capture.window is not None:
        label = f"窗口「{capture.window.title}」"
    else:
        label = "整个屏幕"
    return ToolOutcome(
        content=(
            f"已截取{label}（{capture.width}x{capture.height}），图片已保存为 {rel_path} "
            "并附在本次结果中。"
        ),
        images=[
            ToolImage(
                path=absolute_path,
                media_type="image/png",
                caption=f"桌面截图：{label}",
            )
        ],
        action=ActionResult(
            status=ActionStatus.SUCCEEDED,
            target=label,
            observed={
                "width": capture.width,
                "height": capture.height,
                "bytes": len(capture.png),
            },
        ),
        value={
            "path": rel_path,
            "absolute_path": absolute_path,
            "width": capture.width,
            "height": capture.height,
            "bytes": len(capture.png),
            "window": capture.window.as_dict() if capture.window is not None else None,
        },
    )


_HANDLERS: dict[str, ActionHandler] = {
    "list_windows": _action_list_windows,
    "focus_window": _action_focus_window,
    "move_window": _action_move_window,
    "open_file": _action_open_file,
    "click": _action_click,
    "scroll": _action_scroll,
    "type_text": _action_type_text,
    "press_key": _action_press_key,
    "screenshot": _action_screenshot,
    "get_state": _action_get_state,
}


# —— 工具处理器 ——


async def query_app_action(ctx: ToolContext, args: QueryAppActionArgs) -> ToolOutcome:
    """检索 `app_control` 的动作与参数（只读静态目录，不触碰操作系统）。"""
    del ctx
    group = args.group.strip().lower()
    if group and group not in _ACTION_GROUPS:
        return ToolOutcome(
            content=(
                f"未知分组：{args.group!r}。可用分组："
                + "、".join(f"{name}（{_ACTION_GROUP_LABELS[name]}）" for name in _ACTION_GROUPS)
                + "。"
            ),
            is_error=True,
            code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
            value={"group": group, "groups": list(_ACTION_GROUPS)},
        )
    specs = [spec for spec in _ACTIONS if not group or spec.group == group]
    query = args.query.strip().lower()
    terms = [term for term in re.split(r"[\s,，、/+]+", query) if term]
    scored: list[tuple[int, str, DesktopActionSpec]] = []
    for spec in specs:
        haystack = " ".join([spec.name, spec.group, spec.summary, spec.params, spec.notes]).lower()
        score = sum(1 for term in terms if term in haystack)
        if query == spec.name:
            score += 100
        elif query and query in spec.name:
            score += 10
        elif query and query in spec.group:
            score += 5
        if score > 0:
            scored.append((score, spec.name, spec))
    scored.sort(key=lambda item: (-item[0], item[1]))
    matches = [item[2] for item in scored[: args.limit]]
    if not matches:
        names = "、".join(spec.name for spec in specs)
        return ToolOutcome(
            content=(
                f"未找到与「{args.query}」匹配的桌面动作。可用动作：{names}。"
                "可换更短的关键词（如 窗口、点击、截图），或用 group 过滤。"
            ),
            value={"query": args.query, "group": group or "all", "count": 0, "matches": []},
        )
    lines = [f"匹配到 {len(matches)} 个桌面动作（可选 {len(specs)} 个）："]
    for spec in matches:
        mode_hint = "需进入控制模式" if spec.requires_mode else "无需控制模式"
        lines.append(
            f"- {spec.name}（{spec.group}；{spec.danger.value}；{mode_hint}）：{spec.summary}"
        )
        lines.append(f"  参数：{spec.params}")
        lines.append(f"  说明：{spec.notes}")
    return ToolOutcome(
        content="\n".join(lines),
        value={
            "query": args.query,
            "group": group or "all",
            "count": len(matches),
            "matches": [
                {
                    "name": spec.name,
                    "group": spec.group,
                    "summary": spec.summary,
                    "params": spec.params,
                    "notes": spec.notes,
                    "requires_control_mode": spec.requires_mode,
                    "danger": spec.danger.value,
                }
                for spec in matches
            ],
        },
    )


async def app_control(ctx: ToolContext, args: AppControlArgs) -> ToolOutcome:
    """执行一个桌面动作：先校验动作名与平台，再检查控制模式门。"""
    service = _preflight(ctx)
    if isinstance(service, ToolOutcome):
        return service
    action = args.action.strip().lower()
    spec = _ACTION_BY_NAME.get(action)
    if spec is None:
        names = "、".join(item.name for item in _ACTIONS)
        return ToolOutcome(
            content=f"未知动作：{action!r}。可用动作：{names}（先用 query_app_action 查询参数）。",
            is_error=True,
            code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
            value={"action": action, "available": [item.name for item in _ACTIONS]},
        )
    if not service.available:
        return _unavailable_outcome(service)
    if spec.requires_mode and not service.active:
        return ToolOutcome(
            content=(
                f"动作 {action} 需要在桌面控制模式下执行：请先调用 "
                'windows_control_mode(action="enter")（会要求逐次确认），'
                '任务结束后用 windows_control_mode(action="exit") 交还控制。'
            ),
            is_error=True,
            code=str(ErrorCode.TOOL_DENIED),
            value={"action": action, "control_mode": False, "requires_control_mode": True},
        )
    handler = _HANDLERS[action]
    try:
        return await handler(ctx, service, args.params or {})
    except DesktopError as exc:
        return _error_outcome(action, exc.message, code=exc.code)
    except ToolError as exc:
        return _error_outcome(action, exc.message, code=exc.code)


async def windows_control_mode(ctx: ToolContext, args: WindowsControlModeArgs) -> ToolOutcome:
    """桌面控制模式开关：enter / exit / status（状态由 Runtime 服务持有）。"""
    service = _preflight(ctx)
    if isinstance(service, ToolOutcome):
        return service
    if not service.available:
        return _unavailable_outcome(service)
    action = args.action
    if action == "enter":
        reason = args.reason.strip()
        already_active = service.enter(session_id=ctx.session_id, reason=reason)
        state = service.state()
        if already_active:
            content = (
                f"已处于桌面控制模式（由会话 {state.session_id or '未知'} 开启，"
                f"原因：{state.reason or '未说明'}）。可以继续用 app_control 操作桌面；"
                '任务结束请用 windows_control_mode(action="exit") 交还控制。'
            )
        else:
            content = (
                "已进入桌面控制模式：现在可以用 app_control 枚举/聚焦窗口、点击、输入、"
                "按键与截屏。仅在该任务需要时使用，任务结束后立即调用 "
                'windows_control_mode(action="exit") 交还控制权。'
            )
        return ToolOutcome(
            content=content,
            action=ActionResult(
                status=ActionStatus.SUCCEEDED,
                target="桌面控制模式",
                observed={"active": True, "already_active": already_active},
            ),
            value={"control_mode": state.as_dict(), "already_active": already_active},
        )
    if action == "exit":
        was_active = service.exit()
        state = service.state()
        content = (
            "已退出桌面控制模式，控制权已交还用户。"
            if was_active
            else "当前未处于桌面控制模式（无需退出）。"
        )
        return ToolOutcome(
            content=content,
            action=ActionResult(
                status=ActionStatus.SUCCEEDED,
                target="桌面控制模式",
                observed={"active": False, "was_active": was_active},
            ),
            value={"control_mode": state.as_dict(), "was_active": was_active},
        )
    state = service.state()
    content = (
        f"桌面控制模式：{'已开启' if state.active else '未开启'}（平台：{state.platform}）。"
        + (
            f"开启会话：{state.session_id or '未知'}；原因：{state.reason or '未说明'}。"
            if state.active
            else '需要时调用 windows_control_mode(action="enter")（DESTRUCTIVE，逐次确认）。'
        )
    )
    return ToolOutcome(content=content, value={"control_mode": state.as_dict()})


# —— 危险等级（按参数细化）——


def _action_danger(arguments: dict[str, JsonValue]) -> DangerLevel:
    raw = arguments.get("action")
    action = raw.strip().lower() if isinstance(raw, str) else ""
    spec = _ACTION_BY_NAME.get(action)
    if spec is None:
        # 未知动作按最高副作用档处理（fail-safe，最终仍会被参数校验拒绝）。
        return DangerLevel.EXEC
    return spec.danger


def _control_mode_danger(arguments: dict[str, JsonValue]) -> DangerLevel:
    raw = arguments.get("action")
    action = raw.strip().lower() if isinstance(raw, str) else ""
    return DangerLevel.DESTRUCTIVE if action == "enter" else DangerLevel.READ


# —— 工具定义 ——


def build_desktop_tools() -> list[ToolDefinition]:
    """Windows 桌面控制三件套（所有平台都注册；非 Windows 调用返回不可用）。"""
    return [
        ToolDefinition(
            name="app_control",
            description=(
                "操作 Windows 桌面：枚举/聚焦/移动窗口、打开文件、点击、滚动、键入文本、"
                "按键、截屏。先用 query_app_action 查动作与参数；输入/点击/截屏等动作"
                '须先 windows_control_mode(action="enter") 进入控制模式。'
            ),
            args_model=AppControlArgs,
            handler=app_control,
            danger=DangerLevel.EXEC,
            danger_when=_action_danger,
            concurrency_safe=False,
            source="desktop",
            world="desktop",
            category="desktop",
            timeout_s=30.0,
        ),
        ToolDefinition(
            name="query_app_action",
            description=(
                "检索 app_control 的桌面动作及参数（只读；按关键词模糊匹配，"
                "可用 group=window/input/screen/app/state 过滤）。"
            ),
            args_model=QueryAppActionArgs,
            handler=query_app_action,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            source="desktop",
            world="desktop",
            category="desktop",
            timeout_s=10.0,
        ),
        ToolDefinition(
            name="windows_control_mode",
            description=(
                "桌面控制模式开关：enter=进入控制模式（DESTRUCTIVE，每次强制确认；进入后"
                "才允许 app_control 的输入/点击/截屏等动作）；exit=退出并交还控制；"
                "status=查看状态。本工具每次调用都需要确认。"
            ),
            args_model=WindowsControlModeArgs,
            handler=windows_control_mode,
            danger=DangerLevel.READ,
            danger_when=_control_mode_danger,
            always_confirm=True,
            concurrency_safe=False,
            source="desktop",
            world="desktop",
            category="desktop",
            timeout_s=15.0,
        ),
    ]


__all__ = [
    "MAX_SCREENSHOT_BYTES",
    "SCREENSHOT_DIR_REL",
    "AppControlArgs",
    "DesktopActionSpec",
    "QueryAppActionArgs",
    "WindowsControlModeArgs",
    "app_control",
    "build_desktop_tools",
    "query_app_action",
    "windows_control_mode",
]
