"""桌宠主循环粘合层（PetApp）：输入条提交、事件回放、点击命令分发、Esc 叫停、全屏让位。
全部用假窗口/假控制器驱动，不需要 Win32、Pillow 或真实后端。"""

from __future__ import annotations

import queue
import time
from typing import Any

from universal_agent.interfaces.desktop.pet.app import PetApp
from universal_agent.interfaces.desktop.pet.scene import Rect, Region, Scene

VIEW = Rect(0, 0, 1920, 1080)


class _FakeWin32:
    def __init__(self) -> None:
        self.esc = False
        self.fullscreen = False
        self.slept: list[float] = []
        self.pumped = 0

    def own_process_id(self) -> int:
        return 4321

    def esc_key_down(self) -> bool:
        return self.esc

    def foreground_fullscreen(self, *, own_pid: int | None = None) -> bool:
        return self.fullscreen

    def pump_messages(self) -> None:
        self.pumped += 1

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


class _FakeOverlay:
    def __init__(self) -> None:
        self.visible = True
        self.frames: list[Any] = []
        self.hidden = 0
        self.shown = 0
        self.destroyed = False

    def push_frame(self, image: Any) -> None:
        self.frames.append(image)

    def hide(self) -> None:
        self.visible = False
        self.hidden += 1

    def show(self) -> None:
        self.visible = True
        self.shown += 1

    def destroy(self) -> None:
        self.destroyed = True


class _FakeInputBar:
    def __init__(self) -> None:
        self.visible = False
        self.destroyed = False

    def show(self) -> None:
        self.visible = True

    def hide(self) -> None:
        self.visible = False

    def destroy(self) -> None:
        self.destroyed = True


class _FakeController:
    def __init__(self) -> None:
        self._events: queue.Queue[dict[str, Any]] = queue.Queue()
        self.accept = True
        self.submitted: list[str] = []
        self.cancelled = 0
        self.decisions: list[tuple[str, bool]] = []
        self.answers: list[tuple[str, list[str]]] = []
        self.workbench = 0
        self.started = 0
        self.stopped = 0

    def start(self) -> None:
        self.started += 1

    def stop(self) -> None:
        self.stopped += 1

    def submit(self, text: str) -> bool:
        if not self.accept:
            return False
        self.submitted.append(text)
        return True

    def cancel(self) -> None:
        self.cancelled += 1

    def decide(self, call_id: str, approved: bool) -> None:
        self.decisions.append((call_id, approved))

    def answer(self, question_id: str, answers: list[str]) -> None:
        self.answers.append((question_id, answers))

    def open_workbench(self) -> None:
        self.workbench += 1


def _make_app() -> tuple[PetApp, _FakeController, _FakeWin32, _FakeOverlay, _FakeInputBar]:
    scene = Scene(VIEW, now=time.time())
    controller = _FakeController()
    win32 = _FakeWin32()
    overlay = _FakeOverlay()
    input_bar = _FakeInputBar()
    app = PetApp(
        scene=scene,
        renderer=object(),
        win32_mod=win32,
        overlay=overlay,
        input_bar=input_bar,
        controller=controller,  # type: ignore[arg-type]
        bounds=(0, 0, 1920, 1080),
    )
    return app, controller, win32, overlay, input_bar


# —— 输入条提交 ——


def test_submit_text_starts_task_when_idle_and_blocks_while_working() -> None:
    app, controller, *_ = _make_app()
    app.submit_text("  ")
    assert controller.submitted == [] and app.scene.mode == "idle"

    app.submit_text("  帮我查天气  ")
    assert controller.submitted == ["帮我查天气"]
    assert app.scene.working and app.scene.task_text == "帮我查天气"

    app.submit_text("再查一个")
    assert controller.submitted == ["帮我查天气"]
    assert app.scene.bubble is not None and "我还在做上一件事" in app.scene.bubble.text


def test_submit_text_notices_when_controller_refuses() -> None:
    app, controller, *_ = _make_app()
    controller.accept = False
    app.submit_text("帮我查天气")
    assert not app.scene.working
    assert app.scene.bubble is not None and app.scene.bubble.title == "提示"


def test_pending_question_answers_split_by_pipe_and_validate_count() -> None:
    app, controller, *_ = _make_app()
    app.scene.start_task("帮我定行程", now=time.time())
    app.scene.set_questions(
        [
            {
                "question_id": "q1",
                "questions": [
                    {"question": "去哪？", "options": []},
                    {"question": "几天？", "options": []},
                ],
            }
        ],
        now=time.time(),
    )
    app.submit_text("上海 | 三天")
    assert controller.answers == [("q1", ["上海", "三天"])]
    assert app.scene.bubble is None and app.scene.tool_label == "已提交回答"

    app.scene.set_questions(
        [
            {
                "question_id": "q2",
                "questions": [
                    {"question": "去哪？", "options": []},
                    {"question": "几天？", "options": []},
                ],
            }
        ],
        now=time.time(),
    )
    app.submit_text("只答一个")
    assert controller.answers == [("q1", ["上海", "三天"])]
    assert app.scene.bubble is not None and "需要 2 个回答" in app.scene.bubble.text


# —— 事件回放 ——


def test_drain_events_applies_trajectory_agent_and_session_events() -> None:
    app, controller, *_ = _make_app()
    app.scene.start_task("打开必应搜天气", now=time.time())
    controller._events.put({"type": "session", "session_id": "s-9"})
    controller._events.put({"type": "agent_event", "name": "agent/step-start", "data": {"step": 1}})
    controller._events.put(
        {
            "type": "agent_event",
            "name": "agent/tool-start",
            "data": {"step": 1, "name": "browser_navigate", "arguments": {"url": "x"}},
        }
    )
    controller._events.put(
        {
            "type": "trajectory",
            "data": {
                "kind": "browser_navigate",
                "payload": {"target": "https://www.bing.com/", "viewport": {"w": 1280, "h": 800}},
            },
        }
    )
    controller._events.put(
        {
            "type": "trajectory",
            "data": {
                "kind": "browser_type",
                "payload": {
                    "box": {"x": 420, "y": 180, "w": 520, "h": 44},
                    "viewport": {"w": 1280, "h": 800},
                    "preview": "今天天气",
                },
            },
        }
    )
    controller._events.put(
        {
            "type": "agent_event",
            "name": "agent/turn-end",
            "data": {"reason": "completed", "text": "好了"},
        }
    )
    app.drain_events()

    assert app.scene.session_id == "s-9"
    assert app.scene.step == 1 and app.scene.trace_count == 2
    assert app.scene.mode == "done"
    assert app.scene.bubble is not None and app.scene.bubble.title == "完成了 · 2 项操作"
    assert app.scene.bubble.text == "好了"
    assert app.scene.stage is None and app.scene.paper is None


def test_drain_events_maps_approvals_questions_error_and_notice() -> None:
    app, controller, *_ = _make_app()
    app.scene.start_task("删除文件", now=time.time())
    controller._events.put(
        {
            "type": "approvals",
            "items": [
                {"tool_call_id": "c1", "tool": "run_command", "arguments": {}, "reason": "危险"}
            ],
        }
    )
    controller._events.put(
        {
            "type": "questions",
            "items": [
                {"question_id": "q1", "questions": [{"question": "继续吗？", "options": []}]}
            ],
        }
    )
    app.drain_events()
    assert app.scene.bubble is not None and app.scene.bubble.kind == "question"
    assert app.scene.pending_question is not None

    controller._events.put({"type": "notice", "message": "已完成审批"})
    app.drain_events()
    assert app.scene.bubble is not None and app.scene.bubble.kind == "info"

    controller._events.put({"type": "error", "message": "后端返回 500"})
    app.drain_events()
    assert app.scene.mode == "error"
    assert app.scene.bubble is not None and app.scene.bubble.text == "后端返回 500"


# —— 鼠标命令分发 ——


def test_clicking_bubble_button_calls_controller() -> None:
    app, controller, *_ = _make_app()
    app.scene.start_task("跑命令", now=time.time())
    app.scene.set_approvals(
        [{"tool_call_id": "c1", "tool": "run_command", "arguments": {}, "reason": ""}],
        now=time.time(),
    )
    app.scene.set_regions(
        [
            Region("pet", 1500, 800, 100, 200),
            Region("bubble", 560, 360, 300, 140),
            Region(
                "button", 600, 400, 90, 34, {"action": "approve", "call_id": "c1", "label": "允许"}
            ),
        ]
    )
    app.on_mouse("down", 620, 410)
    app.on_mouse("up", 620, 410)
    assert controller.decisions == [("c1", True)]
    assert app.scene.bubble is None and app.scene.tool_label == "继续执行中"

    app.scene.set_regions(
        [
            Region(
                "button",
                600,
                400,
                90,
                34,
                {"action": "answer_option", "question_id": "q1", "answer": "A", "label": "A"},
            ),
        ]
    )
    app.on_mouse("down", 620, 410)
    app.on_mouse("up", 620, 410)
    assert controller.answers == [("q1", ["A"])]


def test_single_click_pet_opens_workbench_and_right_click_menu_quit() -> None:
    app, controller, *_ = _make_app()
    app.scene.set_regions([Region("pet", 1500, 800, 120, 220)])
    app.on_mouse("down", 1550, 900)
    app.on_mouse("up", 1550, 900)  # 单击桌宠：没有气泡可关 → 打开工作台
    assert controller.workbench == 1
    assert not app.quit_flag

    # 紧跟着的双击落在冷却期里，不重复打开第二个窗口
    app.on_mouse("dblclick", 1550, 900)
    assert controller.workbench == 1

    # 有气泡时单击先收气泡，不抢着打开工作台
    app.scene.show_notice("提示内容", now=time.time())
    app.on_mouse("down", 1550, 900)
    app.on_mouse("up", 1550, 900)
    assert app.scene.bubble is None and controller.workbench == 1

    app.on_mouse("rclick", 300, 300)
    assert app.scene.menu is not None
    app.scene.set_regions(
        [
            Region("menu", 300, 300, 180, 80, {"action": "workbench", "index": 0}),
            Region("menu", 300, 336, 180, 32, {"action": "quit", "index": 1}),
        ]
    )
    app.on_mouse("down", 320, 350)
    app.on_mouse("up", 320, 350)
    assert app.quit_flag is True and app.scene.menu is None


def test_clicking_empty_space_dismisses_bubble() -> None:
    app, *_ = _make_app()
    app.scene.show_notice("提示内容", now=time.time())
    app.scene.set_regions([])
    app.on_mouse("down", 10, 10)
    app.on_mouse("up", 10, 10)
    assert app.scene.bubble is None


def test_dragging_pet_moves_it_without_triggering_click() -> None:
    app, controller, *_ = _make_app()
    app.scene.show_notice("别关我", now=time.time())
    app.scene.set_regions([Region("pet", 1500, 800, 120, 220)])
    start_x, start_y = app.scene.pet_x, app.scene.pet_y
    app.on_mouse("down", 1550, 900)
    app.on_mouse("move", 1400, 850)
    app.on_mouse("up", 1400, 850)
    assert (app.scene.pet_x, app.scene.pet_y) != (start_x, start_y)
    assert app.scene.bubble is not None  # 拖动不会误解为点击而关闭气泡
    assert controller.workbench == 0


# —— Esc 叫停与全屏让位 ——


def test_escape_cancels_working_task_and_closes_bubbles_when_idle() -> None:
    app, controller, win32, _, _input_bar = _make_app()
    app.scene.start_task("长任务", now=time.time())
    win32.esc = True
    app.check_escape(time.time())
    assert controller.cancelled == 1 and app.scene.tool_label == "正在叫停"

    win32.esc = False
    app.check_escape(time.time())  # 没起来，不算第二次上升沿
    assert controller.cancelled == 1

    app.scene.mode = "done"
    app.scene.show_notice("提示", now=time.time())
    win32.esc = True
    app.check_escape(time.time())
    assert controller.cancelled == 1 and app.scene.bubble is None


def test_escape_hides_input_bar_first_and_ignores_just_closed_bar() -> None:
    app, controller, win32, _, input_bar = _make_app()
    app.scene.start_task("任务", now=time.time())
    input_bar.visible = True
    win32.esc = True
    app.check_escape(time.time())
    assert input_bar.visible is False and controller.cancelled == 0

    # 输入条刚收起后 0.25s 内的 Esc 上升沿来自输入条自身，不叫停任务
    win32.esc = False
    app.check_escape(time.time())
    app.input_cancelled()
    win32.esc = True
    app.check_escape(time.time())
    assert controller.cancelled == 0


def test_fullscreen_app_hides_overlay_and_restores_it() -> None:
    app, _, win32, overlay, input_bar = _make_app()
    input_bar.visible = True
    win32.fullscreen = True
    app.poll_fullscreen(10.0)
    assert overlay.visible is False and input_bar.visible is False
    assert overlay.hidden == 1

    win32.fullscreen = False
    app.poll_fullscreen(10.1)  # 0.8s 节流内不重复查询
    assert overlay.visible is False
    app.poll_fullscreen(11.0)
    assert overlay.visible is True and overlay.shown == 1
    app.poll_fullscreen(12.0)
    assert overlay.shown == 1  # 已经可见就不重复 show


class _FakeImage:
    def __init__(self, width: int, height: int, opaque: set[tuple[int, int]]) -> None:
        self.width = width
        self.height = height
        self._opaque = opaque

    def getpixel(self, xy: tuple[int, int]) -> tuple[int, int, int, int]:
        return (0, 0, 0, 255) if xy in self._opaque else (0, 0, 0, 0)


def test_hit_test_passes_pet_through_while_working_but_keeps_bubble_buttons() -> None:
    app, _, _, _, _ = _make_app()
    scene = app.scene
    now = time.time()
    opaque = {(500, 500), (650, 420), (660, 498), (1500, 300)}
    app.last_image = _FakeImage(1920, 1080, opaque)

    # 空闲：桌宠立绘本身可点（拖动/双击/右键），透明处透传
    scene.set_regions([Region("pet", 400, 350, 200, 300, {})])
    assert app.on_hit_test(500, 500) is True
    assert app.on_hit_test(1700, 500) is False

    # 执行中：立绘、纸笔/圆环（不在任何可点区域里）一律透传，
    # 否则覆盖层会吞掉发往目标点的真实自动化点击；气泡与按钮仍可点
    scene.start_task("帮我在窗口里输入文字", now)
    scene.set_regions(
        [
            Region("pet", 400, 350, 200, 300, {}),
            Region("bubble", 600, 380, 300, 160, {}),
            Region("approve", 620, 480, 90, 36, {"call_id": "c1"}),
        ]
    )
    assert app.on_hit_test(500, 500) is False  # 桌宠立绘 → 透传
    assert app.on_hit_test(1500, 300) is False  # 纸笔/圆环/聚焦框 → 透传
    assert app.on_hit_test(650, 420) is True  # 气泡本体
    assert app.on_hit_test(660, 498) is True  # 「允许」按钮
    assert app.on_hit_test(1700, 500) is False  # 完全透明
    assert app.on_hit_test(-10, 20) is False  # 视图外

    app.last_image = None
    assert app.on_hit_test(650, 420) is False
