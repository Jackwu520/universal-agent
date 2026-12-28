"""PetApp ↔ Live2dStage 接线：事件转发、菜单分页、手动表演与无 Live2D 时的降级。"""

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

    def own_process_id(self) -> int:
        return 4321

    def esc_key_down(self) -> bool:
        return self.esc

    def foreground_fullscreen(self, *, own_pid: int | None = None) -> bool:
        return False

    def pump_messages(self) -> None:
        pass

    def sleep(self, seconds: float) -> None:
        pass

    def cursor_pos(self) -> tuple[int, int]:
        return (1200, 500)


class _FakeOverlay:
    def __init__(self) -> None:
        self.visible = True

    def push_frame(self, image: Any) -> None:
        pass

    def hide(self) -> None:
        self.visible = False

    def show(self) -> None:
        self.visible = True

    def destroy(self) -> None:
        pass


class _FakeInputBar:
    def __init__(self) -> None:
        self.visible = False

    def show(self) -> None:
        self.visible = True

    def hide(self) -> None:
        self.visible = False

    def destroy(self) -> None:
        pass


class _FakeController:
    def __init__(self) -> None:
        self._events: queue.Queue[dict[str, Any]] = queue.Queue()
        self.submitted: list[str] = []
        self.cancelled = 0
        self.decisions: list[tuple[str, bool]] = []
        self.answers: list[tuple[str, list[str]]] = []

    def submit(self, text: str) -> bool:
        self.submitted.append(text)
        return True

    def cancel(self) -> None:
        self.cancelled += 1

    def decide(self, call_id: str, approved: bool) -> None:
        self.decisions.append((call_id, approved))

    def answer(self, question_id: str, answers: list[str]) -> None:
        self.answers.append((question_id, answers))

    def open_workbench(self) -> None:
        pass


class _FakeStage:
    """记录所有被调用的舞台接口；`perform` 只接受目录里的名字。"""

    def __init__(self) -> None:
        self.ready = True
        self.image: Any = None
        self.pet_height = 460
        self.pet_width = 420
        self.frame_interval = 1.0 / 28.0
        self.calls: list[tuple[str, Any]] = []

    def _log(self, name: str, value: Any = None) -> None:
        self.calls.append((name, value))

    def kinds(self) -> list[str]:
        return [name for name, _ in self.calls]

    def on_activity(self, now: float) -> None:
        self._log("on_activity")

    def on_submit(self, now: float) -> None:
        self._log("on_submit")

    def on_agent_event(self, name: str, data: Any, now: float) -> None:
        self._log("on_agent_event", name)

    def on_trajectory(self, data: Any, now: float) -> None:
        self._log("on_trajectory", data)

    def on_approvals(self, items: Any, now: float) -> None:
        self._log("on_approvals")

    def on_questions(self, items: Any, now: float) -> None:
        self._log("on_questions")

    def on_error(self, now: float) -> None:
        self._log("on_error")

    def on_approval_decided(self, approved: bool, now: float) -> None:
        self._log("on_approval_decided", approved)

    def on_question_answered(self, now: float) -> None:
        self._log("on_question_answered")

    def on_escape(self, now: float) -> None:
        self._log("on_escape")

    def on_poke(self, now: float, *, drag: bool = False) -> None:
        self._log("on_poke", drag)

    def perform(self, kind: str, name: str, now: float) -> bool:
        self._log("perform", (kind, name))
        return name in {"星星眼", "圆眼镜", "aidale"}

    def tick(self, now: float, *, face: Any, anchors: Any) -> None:
        self._log("tick")


def _make_app(stage: Any | None) -> tuple[PetApp, _FakeController, Scene, _FakeStage | None]:
    scene = Scene(VIEW, now=time.time())
    controller = _FakeController()
    app = PetApp(
        scene=scene,
        renderer=object(),
        win32_mod=_FakeWin32(),
        overlay=_FakeOverlay(),
        input_bar=_FakeInputBar(),
        controller=controller,  # type: ignore[arg-type]
        bounds=(0, 0, 1920, 1080),
        stage=stage,  # type: ignore[arg-type]
    )
    return app, controller, scene, stage if isinstance(stage, _FakeStage) else None


def test_without_stage_main_menu_has_no_live2d_pages() -> None:
    app, _, _, _ = _make_app(None)
    actions = [item.action for item in app._menu_items("main")]
    assert actions == ["workbench", "recenter", "quit"]
    assert not app._live2d


def test_menu_pages_cover_motions_and_paginated_faces_and_props() -> None:
    app, _, _, _ = _make_app(_FakeStage())
    main = [item.action for item in app._menu_items("main")]
    assert main[:4] == ["workbench", "page:motions", "page:faces", "page:props"]

    motions = [item.action for item in app._menu_items("motions")]
    assert motions[0] == "page:main"
    assert [a for a in motions if a.startswith("perform:motion:")] == [
        "perform:motion:idle",
        "perform:motion:aidale",
        "perform:motion:selfie",
        "perform:motion:selfieQuick",
        "perform:motion:ketchup",
        "perform:motion:openLid",
        "perform:motion:bubble",
        "perform:motion:splash",
    ]

    # 13 张脸 = 2 页（8 + 5），31 个挂件 = 4 页（8+8+8+7）
    first_faces = [i.action for i in app._menu_items("faces")]
    assert len([a for a in first_faces if a.startswith("perform:face:")]) == 8
    assert "page:faces:1" in first_faces and "page:faces:-1" not in first_faces
    second_faces = [i.action for i in app._menu_items("faces:1")]
    assert len([a for a in second_faces if a.startswith("perform:face:")]) == 5
    assert "page:faces:0" in second_faces
    assert not any("下一页" in i.label for i in app._menu_items("faces:1"))

    last_props = [i.action for i in app._menu_items("props:3")]
    assert len([a for a in last_props if a.startswith("perform:prop:")]) == 7
    assert not any("下一页" in i.label for i in app._menu_items("props:3"))
    assert "page:props:2" in last_props


def test_menu_page_click_reopens_menu_and_perform_calls_stage() -> None:
    app, _controller, scene, stage = _make_app(_FakeStage())
    assert stage is not None
    app._open_menu(400, 300, time.time())
    assert scene.menu is not None
    app._execute({"cmd": "menu", "action": "page:motions"})
    assert scene.menu is not None
    assert scene.menu.items[1].action == "perform:motion:idle"

    app._execute({"cmd": "menu", "action": "perform:motion:aidale"})
    assert ("perform", ("motion", "aidale")) in stage.calls
    assert scene.menu is None

    app._execute({"cmd": "menu", "action": "perform:face:不存在的脸"})
    assert scene.bubble is not None  # 演不了时给提示，不静默


def test_events_and_actions_are_forwarded_to_stage() -> None:
    app, controller, _scene, stage = _make_app(_FakeStage())
    assert stage is not None
    now = time.time()
    controller._events.put({"type": "agent_event", "name": "agent/tool-start", "data": {}})
    controller._events.put({"type": "trajectory", "data": {"kind": "browser_click", "payload": {}}})
    controller._events.put({"type": "approvals", "items": [{"tool_call_id": "c1"}]})
    controller._events.put({"type": "questions", "items": []})
    controller._events.put({"type": "error", "message": "坏了"})
    app.drain_events()
    for expected in (
        "on_agent_event",
        "on_trajectory",
        "on_approvals",
        "on_questions",
        "on_error",
    ):
        assert expected in stage.kinds()

    # 提交任务
    app.submit_text("帮我查天气")
    assert ("on_submit", None) in stage.calls
    assert controller.submitted == ["帮我查天气"]

    # 审批按钮
    app._execute({"cmd": "decide", "call_id": "c1", "approved": True})
    assert ("on_approval_decided", True) in stage.calls
    assert controller.decisions == [("c1", True)]

    # 回答选项
    app._execute({"cmd": "answer", "question_id": "q1", "answers": ["A"]})
    assert ("on_question_answered", None) in stage.calls
    assert controller.answers == [("q1", ["A"])]
    assert now > 0


def test_escape_while_working_forwards_cancel_signal() -> None:
    app, controller, scene, stage = _make_app(_FakeStage())
    assert stage is not None
    assert isinstance(app.win32, _FakeWin32)
    scene.start_task("做事", time.time())
    app.win32.esc = True  # 上升沿触发
    app.check_escape(time.time())
    assert controller.cancelled == 1
    assert ("on_escape", None) in stage.calls


def test_poke_and_drag_on_pet_forward_to_stage() -> None:
    app, _, scene, stage = _make_app(_FakeStage())
    assert stage is not None
    scene.set_regions([Region("pet", 800.0, 600.0, 200.0, 220.0, {})])
    # 单击：down → up 不移动
    app.on_mouse("down", 900, 700)
    app.on_mouse("up", 900, 700)
    assert ("on_poke", False) in stage.calls
    # 拖动：down → move 超过阈值 → 发 drag
    app.on_mouse("down", 900, 700)
    app.on_mouse("move", 980, 700)
    assert ("on_poke", True) in stage.calls
    app.on_mouse("up", 980, 700)
