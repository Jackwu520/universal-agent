"""桌宠场景状态机：把会话流事件与真实操作轨迹折叠成"画面上该有什么"。

这里不画任何像素、不碰 Win32：只维护状态（站位、行走目标、纸笔逐字、点击高亮、
气泡/审批/问答、浏览器舞台映射、可点区域）。渲染层按状态出帧，窗口层把事件送进来。
因此场景逻辑可以在非 Windows 的 CI 里用纯 Python 测试。

坐标约定：**全部是虚拟屏幕物理像素（绝对屏幕坐标）**，左上角为原点；渲染层按
`view` 平移；命中测试直接用绝对坐标。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

# 走动速度（像素/秒）与纸笔逐字速度（字符/秒）。
WALK_SPEED = 1400.0
TYPE_CPS = 16.0
RING_SEC = 0.9
FOCUS_SEC = 2.4
BOX_FOCUS_SEC = 1.6
RESULT_TTL = 30.0
ERROR_TTL = 12.0
INFO_TTL = 5.0
# 真实桌面动作时桌宠站立点与目标点的水平间距：立绘半宽 140、纸笔再向右伸 ~92，
# 留 300 才能保证立绘/纸笔都不压住目标点（覆盖层不透传落在自己像素上的真实点击）。
_DESKTOP_STANDOFF = 300.0

Mode = Literal["idle", "working", "done", "error"]
BubbleKind = Literal["info", "result", "error", "approval", "question"]


def _as_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    return default


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _short_url(url: str) -> str:
    try:
        host = urlsplit(url).netloc or url
    except ValueError:
        host = url
    return host[:40] or "网页"


@dataclass(slots=True)
class Rect:
    x: float
    y: float
    w: float
    h: float

    @property
    def center(self) -> tuple[float, float]:
        return (self.x + self.w / 2.0, self.y + self.h / 2.0)

    def contains(self, px: float, py: float) -> bool:
        return self.x <= px <= self.x + self.w and self.y <= py <= self.y + self.h


@dataclass(slots=True)
class Region:
    """可点区域（绝对屏幕坐标）。`payload` 决定点击后做什么。"""

    name: str
    x: float
    y: float
    w: float
    h: float
    payload: dict[str, Any] = field(default_factory=dict)

    def contains(self, px: float, py: float) -> bool:
        return self.x <= px <= self.x + self.w and self.y <= py <= self.y + self.h


@dataclass(slots=True)
class Button:
    action: str  # approve | deny | answer_option | dismiss
    label: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Bubble:
    kind: BubbleKind
    title: str
    text: str
    buttons: list[Button] = field(default_factory=list)
    created_at: float = 0.0
    expires_at: float | None = None
    pinned: bool = False


@dataclass(slots=True)
class MenuItem:
    action: str
    label: str


@dataclass(slots=True)
class Menu:
    x: float
    y: float
    items: list[MenuItem]
    opened_at: float
    hover: int = -1


@dataclass(slots=True)
class Paper:
    """桌宠手里那张纸：真实输入文本的逐字呈现。"""

    text: str
    start: float
    shown: float = 0.0
    done_at: float | None = None

    def visible_text(self) -> str:
        return self.text[: int(self.shown)]

    @property
    def typing(self) -> bool:
        return self.shown < len(self.text)


@dataclass(slots=True)
class Ring:
    x: float
    y: float
    start: float
    kind: str = "click"


@dataclass(slots=True)
class FocusHint:
    rect: Rect
    title: str
    start: float


@dataclass(slots=True)
class Stage:
    """浏览器舞台：无头模式下一块"映射屏"，有头模式下就是真实窗口的视口矩形。"""

    rect: Rect
    viewport_w: float
    viewport_h: float
    kind: Literal["headless", "headed"]
    url: str
    started: float


def tool_label(name: str, arguments: Any) -> str:
    """把工具名 + 参数翻译成进度条上的一句人话。"""
    args = _as_dict(arguments)
    if name == "app_control":
        action = str(args.get("action") or "")
        params = _as_dict(args.get("params"))
        if action == "click":
            return "双击桌面" if params.get("double") else "点击屏幕"
        if action == "type_text":
            return "输入文字"
        if action == "press_key":
            return f"按键 {params.get('key', '')}".strip()
        if action == "focus_window":
            return "切换窗口"
        if action == "open_file":
            return "打开文件"
        if action == "scroll":
            return "滚动滚轮"
        if action == "screenshot":
            return "截取屏幕"
        if action in {"list_windows", "get_state"}:
            return "查看桌面"
        if action == "move_window":
            return "移动窗口"
        return "操作桌面"
    if name == "windows_control_mode":
        return "桌面控制模式"
    if name == "browser_navigate":
        return "打开网页"
    if name == "browser_click":
        return "点击网页元素"
    if name == "browser_type":
        return "填写网页输入框"
    if name == "browser_press_key":
        return "网页按键"
    if name == "browser_scroll":
        return "滚动网页"
    if name == "browser_hover":
        return "悬停网页元素"
    if name == "browser_select":
        return "选择下拉选项"
    if name == "browser_batch":
        return "批量操作网页"
    if name == "browser_snapshot":
        return "读取网页内容"
    if name.startswith("browser_"):
        return "操作网页"
    return name[:24] or "执行中"


class Scene:
    """桌宠的全部可见状态。线程约定：只在 UI 线程（主循环）里读写。"""

    def __init__(
        self, view: Rect, *, now: float | None = None, anchor: Rect | None = None
    ) -> None:
        now = time.time() if now is None else now
        self.view = view
        # 主屏锚点（`view` 是所有显示器拼成的虚拟桌面；多屏时初始站位、浏览器舞台、
        # 进度条都以主屏为基准，避免落在两块屏的接缝或副屏上）。
        self.anchor = anchor or view
        self.created_at = now
        # 初始站位：主屏右下角，脚底锚点。
        self.pet_x = self.anchor.x + self.anchor.w - 210.0
        self.pet_y = self.anchor.y + self.anchor.h - 46.0
        self.walk_target: tuple[float, float] | None = None
        self.facing = -1
        self.mode: Mode = "idle"
        self.task_text = ""
        self.step = 0
        self.tool_name = ""
        self.tool_label = ""
        self.started_at = 0.0
        self.finished_at = 0.0
        self.session_id = ""
        self.bubble: Bubble | None = None
        self.paper: Paper | None = None
        self.rings: list[Ring] = []
        self.focus: FocusHint | None = None
        self.box_focus: tuple[Rect, float] | None = None
        self.stage: Stage | None = None
        self.menu: Menu | None = None
        self.regions: list[Region] = []
        self.ever_used = False
        self.trace_count = 0
        self.pending_question: dict[str, Any] | None = None
        self._last_point = (view.x + view.w / 2.0, view.y + view.h / 2.0)
        self._last_tick = now

    # —— 基础 ——

    @property
    def working(self) -> bool:
        return self.mode == "working"

    def set_view(self, view: Rect) -> None:
        self.view = view
        self.pet_x, self.pet_y = self._clamp_point(self.pet_x, self.pet_y)
        self.walk_target = None

    def set_regions(self, regions: list[Region]) -> None:
        self.regions = regions

    def hit(self, px: float, py: float) -> Region | None:
        """后画的区域在上层：反向扫描，第一个命中的就是最上层。"""
        for region in reversed(self.regions):
            if region.contains(px, py):
                return region
        return None

    def _clamp_point(self, x: float, y: float) -> tuple[float, float]:
        margin_x, top_margin, bottom_margin = 160.0, 340.0, 30.0
        lo_x = self.view.x + margin_x
        hi_x = self.view.x + self.view.w - margin_x
        lo_y = self.view.y + top_margin
        hi_y = self.view.y + self.view.h - bottom_margin
        if hi_x < lo_x:
            lo_x = hi_x = self.view.x + self.view.w / 2.0
        if hi_y < lo_y:
            lo_y = hi_y = self.view.y + self.view.h / 2.0
        return (min(max(x, lo_x), hi_x), min(max(y, lo_y), hi_y))

    def move_pet(self, x: float, y: float) -> None:
        """拖动落点：直接落位并取消行走目标。"""
        self.pet_x, self.pet_y = self._clamp_point(x, y)
        self.walk_target = None

    # —— 任务生命周期 ——

    def start_task(self, text: str, now: float) -> None:
        self.mode = "working"
        self.ever_used = True
        self.task_text = text.strip()
        self.step = 0
        self.tool_name = ""
        self.tool_label = "理解任务"
        self.started_at = now
        self.trace_count = 0
        self.bubble = None
        self.paper = None
        self.rings = []
        self.focus = None
        self.box_focus = None
        self.stage = None
        self.menu = None
        self.pending_question = None

    def fail(self, message: str, now: float, *, title: str = "出错了") -> None:
        self.mode = "error"
        self.finished_at = now
        self.tool_label = ""
        self.paper = None
        self.bubble = Bubble(
            kind="error",
            title=title,
            text=message,
            created_at=now,
            expires_at=now + ERROR_TTL,
        )

    def show_notice(self, message: str, now: float, *, title: str = "提示") -> None:
        self.bubble = Bubble(
            kind="info",
            title=title,
            text=message,
            created_at=now,
            expires_at=now + INFO_TTL,
        )

    def dismiss_bubble(self) -> bool:
        if self.bubble is None:
            return False
        self.bubble = None
        return True

    def open_menu(self, x: float, y: float, items: list[MenuItem], now: float) -> None:
        self.menu = Menu(x=x, y=y, items=items, opened_at=now)

    def close_menu(self) -> bool:
        if self.menu is None:
            return False
        self.menu = None
        return True

    def update_hover(self, x: float, y: float) -> bool:
        """更新右键菜单的悬停项；返回是否需要重绘。"""
        if self.menu is None:
            return False
        index = -1
        for region in self.regions:
            if region.name == "menu" and region.contains(x, y):
                index = int(region.payload.get("index", -1))
                break
        if index == self.menu.hover:
            return False
        self.menu.hover = index
        return True

    # —— 会话流事件 ——

    def handle_agent_event(self, name: str, data: Any, now: float) -> None:
        payload = _as_dict(data)
        if name in {"agent/turn-start", "agent/step-start"}:
            if self.mode != "working":
                return
            if name == "agent/step-start":
                self.step = max(self.step, int(_as_float(payload.get("step"))))
                if not self.tool_name:
                    self.tool_label = "思考中"
            return
        if name == "agent/tool-start":
            if self.mode != "working":
                return
            self.step = max(self.step, int(_as_float(payload.get("step"))))
            self.tool_name = str(payload.get("name") or "")
            self.tool_label = tool_label(self.tool_name, payload.get("arguments"))
            return
        if name == "agent/notice":
            text = str(payload.get("text") or "").strip()
            if text and self.mode in {"working", "idle", "done"}:
                self.show_notice(text, now)
            return
        if name == "agent/turn-end":
            self._finish_turn(payload, now)
            return

    def _finish_turn(self, payload: dict[str, Any], now: float) -> None:
        reason = str(payload.get("reason") or "")
        text = str(payload.get("text") or "").strip()
        self.finished_at = now
        self.paper = None
        self.rings = []
        self.focus = None
        self.box_focus = None
        self.stage = None
        self.pending_question = None
        self.tool_name = ""
        self.tool_label = ""
        if reason == "completed":
            self.mode = "done"
            if not text:
                if self.trace_count:
                    text = f"已执行 {self.trace_count} 项操作。"
                else:
                    text = "（模型没有返回文字内容）"
            self.bubble = Bubble(
                kind="result",
                title="完成了" if self.trace_count == 0 else f"完成了 · {self.trace_count} 项操作",
                text=text,
                created_at=now,
                expires_at=now + RESULT_TTL,
            )
            return
        self.mode = "error"
        if reason in {"aborted", "interrupted"} or payload.get("cancel_cause"):
            title = "已叫停"
            body = text or "已按你的要求停止本轮执行。"
        elif reason == "blocked":
            title = "被拦下了"
            body = text or "执行被权限策略或审批拦下，没有继续。"
        else:
            title = "这一轮没跑完"
            body = text or f"结束原因：{reason or '未知'}"
        self.bubble = Bubble(
            kind="error",
            title=title,
            text=body,
            created_at=now,
            expires_at=now + ERROR_TTL,
        )

    # —— 真实操作轨迹 ——

    def handle_trajectory(self, event: dict[str, Any], now: float) -> None:
        if self.mode != "working":
            return
        kind = str(event.get("kind") or "")
        payload = _as_dict(event.get("payload"))
        self.trace_count += 1
        if kind == "click":
            x = _as_float(payload.get("x"), self._last_point[0])
            y = _as_float(payload.get("y"), self._last_point[1])
            self.tool_label = "双击屏幕" if payload.get("double") else "点击屏幕"
            self._approach(x, y, now, gap=_DESKTOP_STANDOFF)
            return
        if kind == "type":
            text = str(payload.get("text") or "")
            self.tool_label = "正在输入文字"
            self.paper = Paper(text=text, start=now) if text else None
            if not text:
                chars = int(_as_float(payload.get("chars")))
                self.tool_label = f"已输入 {chars} 个字符"
            return
        if kind == "press_key":
            combo = str(payload.get("combo") or payload.get("key") or "")
            self.tool_label = f"按键 {combo}".strip()
            return
        if kind == "open_file":
            target = str(payload.get("target") or "")
            name = target.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
            self.tool_label = f"打开 {name or '文件'}"
            return
        if kind == "scroll":
            self.tool_label = "滚动滚轮"
            if payload.get("x") is not None and payload.get("y") is not None:
                self._approach(
                    _as_float(payload.get("x")),
                    _as_float(payload.get("y")),
                    now,
                    ring_kind="scroll",
                    gap=_DESKTOP_STANDOFF,
                )
            return
        if kind == "focus_window":
            title = str(payload.get("title") or "")
            rect = Rect(
                _as_float(payload.get("x")),
                _as_float(payload.get("y")),
                _as_float(payload.get("width")),
                _as_float(payload.get("height")),
            )
            if rect.w >= 200 and rect.h >= 120:
                self.focus = FocusHint(rect=rect, title=title, start=now)
                self._approach(
                    rect.x + rect.w - 110.0,
                    rect.y + 110.0,
                    now,
                    ring=False,
                    gap=_DESKTOP_STANDOFF,
                )
            self.tool_label = f"切换到「{title[:18]}」" if title else "切换窗口"
            return
        if kind.startswith("browser_"):
            self._handle_browser(kind[len("browser_") :], payload, now)

    def _handle_browser(self, action: str, payload: dict[str, Any], now: float) -> None:
        if action == "navigate":
            url = str(payload.get("target") or "")
            self._update_stage(payload, now, url)
            self.tool_label = f"打开网页 {_short_url(url)}"
            if self.stage is not None:
                rect = self.stage.rect
                self._approach(rect.x + rect.w - 90.0, rect.y + rect.h * 0.42, now, ring=False)
            return
        point = self._update_stage(payload, now, "")
        labels = {
            "click": "点击网页元素",
            "type": "填写网页",
            "key": "网页按键",
            "scroll": "滚动网页",
            "hover": "悬停元素",
            "select": "选择选项",
        }
        self.tool_label = labels.get(action, "操作网页")
        if action == "type":
            preview = str(payload.get("preview") or "")
            self.paper = Paper(text=preview, start=now) if preview else None
        if action == "key":
            combo = str(payload.get("target") or "")
            self.tool_label = f"网页按键 {combo}".strip()
        if point is not None:
            self._approach(point[0], point[1], now, ring_kind="browser")

    def _update_stage(
        self, payload: dict[str, Any], now: float, url: str
    ) -> tuple[float, float] | None:
        """据视口/元素矩形/有头原点更新舞台，并返回目标点在屏幕上的坐标。"""
        viewport = _as_dict(payload.get("viewport"))
        vw = max(1.0, _as_float(viewport.get("w"), 1280.0))
        vh = max(1.0, _as_float(viewport.get("h"), 800.0))
        box = payload.get("box") if isinstance(payload.get("box"), dict) else None
        origin = payload.get("origin") if isinstance(payload.get("origin"), dict) else None
        previous_url = self.stage.url if self.stage is not None else ""
        if origin is not None:
            ox = _as_float(origin.get("x"))
            oy = _as_float(origin.get("y"))
            stage = Stage(
                rect=Rect(ox, oy, vw, vh),
                viewport_w=vw,
                viewport_h=vh,
                kind="headed",
                url=url or previous_url,
                started=now,
            )
        else:
            stage = Stage(
                rect=self._stage_rect(vw, vh),
                viewport_w=vw,
                viewport_h=vh,
                kind="headless",
                url=url or previous_url,
                started=now,
            )
        self.stage = stage
        if box is None:
            return None
        bx = _as_float(box.get("x"))
        by = _as_float(box.get("y"))
        bw = max(1.0, _as_float(box.get("w"), 1.0))
        bh = max(1.0, _as_float(box.get("h"), 1.0))
        if stage.kind == "headed":
            abs_rect = Rect(stage.rect.x + bx, stage.rect.y + by, bw, bh)
        else:
            scale = stage.rect.w / vw
            abs_rect = Rect(
                stage.rect.x + bx * scale,
                stage.rect.y + by * scale,
                bw * scale,
                bh * scale,
            )
        self.box_focus = (abs_rect, now)
        return abs_rect.center

    def _stage_rect(self, vw: float, vh: float) -> Rect:
        anchor = self.anchor
        max_w = min(anchor.w * 0.44, 800.0)
        max_h = min(anchor.h * 0.60, 520.0)
        scale = min(max_w / vw, max_h / vh)
        w, h = vw * scale, vh * scale
        x = anchor.x + anchor.w - w - 36.0
        y = anchor.y + (anchor.h - h) * 0.45
        return Rect(x, y, w, h)

    def _approach(
        self,
        x: float,
        y: float,
        now: float,
        *,
        ring_kind: str = "click",
        ring: bool = True,
        gap: float = 150.0,
    ) -> None:
        """走到目标旁边：默认站目标左侧偏下，靠屏幕左缘时改站右侧。

        `gap` 是站立点与目标点的水平距离。浏览器舞台是图示，150 够用；
        真实桌面动作要保证桌宠立绘（半宽 140）和纸笔都不压住目标点，否则
        覆盖层的点击命中（alpha≥8 不透传）会吞掉发往目标点的真实鼠标点击，
        所以桌面动作传 `_DESKTOP_STANDOFF`。
        """
        offset_x = -gap if (x - gap) >= self.view.x + 170.0 else gap
        self.walk_target = self._clamp_point(x + offset_x, y + 96.0)
        self._last_point = (x, y)
        if ring:
            self.rings.append(Ring(x=x, y=y, start=now, kind=ring_kind))
            if len(self.rings) > 12:
                self.rings = self.rings[-12:]

    # —— 审批与问答轮询 ——

    def set_approvals(self, items: Any, now: float) -> None:
        if self.mode != "working":
            return
        rows = [row for row in items if isinstance(row, dict)] if isinstance(items, list) else []
        if not rows:
            if self.bubble is not None and self.bubble.kind == "approval":
                self.bubble = None
                self.tool_label = "继续执行中"
            return
        first = rows[0]
        call_id = str(first.get("tool_call_id") or first.get("approval_id") or "")
        if self.bubble is not None and self.bubble.kind == "approval":
            if self.bubble.buttons and self.bubble.buttons[0].payload.get("call_id") == call_id:
                return
        tool = str(first.get("tool") or "工具")
        reason = str(first.get("reason") or "").strip()
        args = _as_dict(first.get("arguments"))
        summary = "、".join(f"{key}={value}" for key, value in list(args.items())[:3])
        text = f"要执行 {tool}" + (f"（{summary[:60]}）" if summary else "")
        if reason:
            text += f"\n原因：{reason[:80]}"
        self.bubble = Bubble(
            kind="approval",
            title="需要你确认",
            text=text,
            buttons=[
                Button("approve", "允许", {"call_id": call_id}),
                Button("deny", "拒绝", {"call_id": call_id}),
            ],
            created_at=now,
            pinned=True,
        )
        self.tool_label = "等待你的确认"

    def set_questions(self, items: Any, now: float) -> None:
        if self.mode != "working":
            return
        rows = [row for row in items if isinstance(row, dict)] if isinstance(items, list) else []
        if not rows:
            if self.bubble is not None and self.bubble.kind == "question":
                self.bubble = None
            self.pending_question = None
            return
        first = rows[0]
        qid = str(first.get("question_id") or "")
        questions = [q for q in first.get("questions", []) if isinstance(q, dict)]
        if not questions:
            return
        if len(questions) > 1:
            lines = [
                f"{index}. {str(q.get('question') or '')[:40]}"
                for index, q in enumerate(questions, start=1)
            ]
            self.pending_question = {
                "question_id": qid,
                "count": len(questions),
                "questions": questions,
                "option_mode": False,
            }
            self.bubble = Bubble(
                kind="question",
                title=f"需要你回答 {len(questions)} 个问题",
                text="\n".join(lines) + f"\n按 Alt+空格 输入答案，用 | 分隔 {len(questions)} 项",
                created_at=now,
                pinned=True,
            )
            return
        question = questions[0]
        title = str(question.get("header") or "").strip() or "需要你的回答"
        text = str(question.get("question") or "").strip()
        options = [opt for opt in question.get("options", []) if isinstance(opt, dict)]
        buttons = [
            Button(
                "answer_option",
                str(opt.get("label") or "")[:16] or "选项",
                {
                    "question_id": qid,
                    "answer": str(opt.get("label") or ""),
                    "label": str(opt.get("label") or ""),
                },
            )
            for opt in options[:4]
            if str(opt.get("label") or "").strip()
        ]
        self.pending_question = {
            "question_id": qid,
            "count": 1,
            "questions": questions,
            "option_mode": bool(buttons),
        }
        if not buttons:
            text = f"{text}\n按 Alt+空格 输入回答"
        self.bubble = Bubble(
            kind="question",
            title=title,
            text=text,
            buttons=buttons,
            created_at=now,
            pinned=True,
        )

    # —— 点击解析 ——

    def click(self, region: Region) -> dict[str, Any] | None:
        """把一次点击翻译成控制命令（app 层执行）；气泡 UI 状态在这里就地更新。"""
        if region.name == "button":
            action = str(region.payload.get("action") or "")
            if action in {"approve", "deny"}:
                call_id = str(region.payload.get("call_id") or "")
                self.bubble = None
                self.tool_label = "继续执行中" if action == "approve" else "正在停止"
                return {"cmd": "decide", "call_id": call_id, "approved": action == "approve"}
            if action == "answer_option":
                self.bubble = None
                label = str(region.payload.get("label") or "")
                self.tool_label = f"已选择：{label[:20]}"
                return {
                    "cmd": "answer",
                    "question_id": str(region.payload.get("question_id") or ""),
                    "answers": [str(region.payload.get("answer") or "")],
                }
            if action == "dismiss":
                self.bubble = None
                return None
        if region.name == "menu":
            self.menu = None
            return {"cmd": "menu", "action": str(region.payload.get("action") or "")}
        return None

    # —— 时间推进 ——

    def tick(self, now: float) -> None:
        dt = min(max(now - self._last_tick, 0.0), 0.25)
        self._last_tick = now
        if self.walk_target is not None:
            tx, ty = self.walk_target
            dx, dy = tx - self.pet_x, ty - self.pet_y
            dist = math.hypot(dx, dy)
            if dist <= 1e-6:
                self.walk_target = None
            else:
                self.facing = 1 if dx >= 0 else -1
                step = WALK_SPEED * dt
                if dist <= max(step, 4.0):
                    self.pet_x, self.pet_y = tx, ty
                    self.walk_target = None
                else:
                    self.pet_x += dx / dist * step
                    self.pet_y += dy / dist * step
        if self.paper is not None:
            total = len(self.paper.text)
            self.paper.shown = min(float(total), max(0.0, now - self.paper.start) * TYPE_CPS)
            if self.paper.shown >= total and self.paper.done_at is None:
                self.paper.done_at = now
            if self.paper.done_at is not None and now - self.paper.done_at > 2.2:
                self.paper = None
        if self.rings:
            self.rings = [ring for ring in self.rings if now - ring.start < RING_SEC]
        if self.focus is not None and now - self.focus.start > FOCUS_SEC:
            self.focus = None
        if self.box_focus is not None and now - self.box_focus[1] > BOX_FOCUS_SEC:
            self.box_focus = None
        if self.bubble is not None and self.bubble.expires_at is not None:
            if now >= self.bubble.expires_at:
                self.bubble = None

    def frame_interval(self) -> float:
        """下一帧间隔（秒）：有动作时 20fps 上下，纯待机 4fps。"""
        if self.walk_target is not None or self.rings:
            return 0.045
        if self.paper is not None and self.paper.typing:
            return 0.05
        if self.mode == "working":
            return 0.12
        return 0.25
