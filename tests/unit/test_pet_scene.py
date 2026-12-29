"""桌宠场景状态机：事件 → 站位/纸笔/高亮/气泡/可点区域，全部纯 Python、无 Win32。"""

from __future__ import annotations

from universal_agent.interfaces.desktop.pet.scene import (
    BOX_FOCUS_SEC,
    FOCUS_SEC,
    TYPE_CPS,
    Bubble,
    MenuItem,
    Rect,
    Region,
    Scene,
    tool_label,
)

VIEW = Rect(0, 0, 1920, 1080)


def _scene() -> Scene:
    return Scene(VIEW, now=1000.0)


def _working_scene(text: str = "帮我查一下天气") -> Scene:
    scene = _scene()
    scene.start_task(text, now=1000.0)
    return scene


# —— 工具名翻译 ——


def test_tool_label_maps_desktop_and_browser_tools_to_plain_language() -> None:
    assert tool_label("app_control", {"action": "click", "params": {"x": 1, "y": 2}}) == "点击屏幕"
    assert tool_label("app_control", {"action": "click", "params": {"double": True}}) == "双击桌面"
    assert tool_label("app_control", {"action": "type_text", "params": {"text": "x"}}) == "输入文字"
    assert (
        tool_label("app_control", {"action": "press_key", "params": {"key": "enter"}})
        == "按键 enter"
    )
    assert tool_label("app_control", {"action": "focus_window", "params": {}}) == "切换窗口"
    assert tool_label("app_control", {"action": "open_file", "params": {}}) == "打开文件"
    assert tool_label("app_control", {"action": "scroll", "params": {}}) == "滚动滚轮"
    assert tool_label("app_control", {"action": "unknown"}) == "操作桌面"
    assert tool_label("windows_control_mode", {}) == "桌面控制模式"
    assert tool_label("browser_navigate", {}) == "打开网页"
    assert tool_label("browser_type", {}) == "填写网页输入框"
    assert tool_label("browser_click", {}) == "点击网页元素"
    assert tool_label("browser_snapshot", {}) == "读取网页内容"
    assert tool_label("browser_batch", {}) == "批量操作网页"
    assert tool_label("custom_tool", {}) == "custom_tool"


# —— 任务生命周期与进度 ——


def test_start_task_resets_previous_visuals_and_tool_start_drives_progress() -> None:
    scene = _working_scene("旧任务")
    scene.step = 4
    scene.tool_label = "旧标签"
    scene.bubble = Bubble(kind="info", title="t", text="x")

    scene.start_task("新任务", now=2000.0)
    assert scene.mode == "working" and scene.working
    assert scene.task_text == "新任务"
    assert (scene.step, scene.tool_label, scene.bubble, scene.ever_used) == (
        0,
        "理解任务",
        None,
        True,
    )

    scene.handle_agent_event("agent/step-start", {"turn": 1, "step": 2}, now=2001.0)
    assert (scene.step, scene.tool_label) == (2, "思考中")
    scene.handle_agent_event(
        "agent/tool-start",
        {
            "turn": 1,
            "step": 3,
            "tool_call_id": "c1",
            "name": "app_control",
            "arguments": {"action": "click", "params": {"x": 900, "y": 500}},
        },
        now=2002.0,
    )
    assert scene.step == 3
    assert scene.tool_name == "app_control"
    assert scene.tool_label == "点击屏幕"
    assert scene.handle_agent_event("agent/notice", {"text": "  "}, now=2002.5) is None
    assert scene.bubble is None
    # 非 working 状态下忽略流事件
    scene.mode = "done"
    scene.handle_agent_event("agent/tool-start", {"name": "app_control"}, now=2003.0)
    assert scene.tool_label == "点击屏幕"


# —— 真实轨迹：桌面 ——


def test_desktop_click_walks_next_to_target_and_adds_ring() -> None:
    scene = _working_scene()
    scene.handle_trajectory(
        {"kind": "click", "session_id": "s1", "payload": {"x": 900, "y": 500, "double": False}},
        now=1001.0,
    )
    assert scene.trace_count == 1
    assert scene.rings and (scene.rings[-1].x, scene.rings[-1].y) == (900, 500)
    assert scene.walk_target == (600, 596)  # 站目标左侧 300、下方 96（立绘/纸笔不压住目标点）
    start_x = scene.pet_x
    scene.tick(now=1001.1)
    assert scene.pet_x < start_x
    assert scene.walk_target is not None  # 1400px/s，0.1s 只走 140px，还没到

    scene.handle_trajectory(
        {"kind": "click", "payload": {"x": 100, "y": 500, "double": False}}, now=1002.0
    )
    assert scene.walk_target == (400, 596)  # 靠左缘时改站目标右侧


def test_desktop_double_click_type_scroll_focus_and_open_file_trajectories() -> None:
    scene = _working_scene()
    scene.handle_trajectory(
        {"kind": "click", "payload": {"x": 900, "y": 500, "double": True}}, now=1001.0
    )
    assert scene.tool_label == "双击屏幕"

    scene.handle_trajectory(
        {"kind": "type", "payload": {"text": "你好世界", "chars": 4}}, now=1002.0
    )
    assert scene.paper is not None and scene.paper.text == "你好世界"
    assert scene.tool_label == "正在输入文字"
    scene.tick(now=1002.0 + 2 / TYPE_CPS)
    assert scene.paper is not None and scene.paper.visible_text() == "你好"

    scene.handle_trajectory({"kind": "type", "payload": {"text": "", "chars": 9}}, now=1003.0)
    assert scene.paper is None and scene.tool_label == "已输入 9 个字符"

    scene.handle_trajectory({"kind": "press_key", "payload": {"combo": "Ctrl+S"}}, now=1004.0)
    assert scene.tool_label == "按键 Ctrl+S"

    scene.handle_trajectory(
        {"kind": "scroll", "payload": {"clicks": -3, "x": None, "y": None}}, now=1005.0
    )
    assert scene.tool_label == "滚动滚轮" and scene.walk_target is not None
    rings_before = len(scene.rings)
    scene.handle_trajectory(
        {"kind": "scroll", "payload": {"clicks": 3, "x": 600, "y": 400}}, now=1006.0
    )
    assert len(scene.rings) == rings_before + 1 and scene.rings[-1].kind == "scroll"

    scene.handle_trajectory(
        {
            "kind": "focus_window",
            "payload": {
                "window_id": 1,
                "title": "记事本",
                "x": 100,
                "y": 80,
                "width": 800,
                "height": 600,
            },
        },
        now=1007.0,
    )
    assert scene.focus is not None and scene.focus.rect == Rect(100, 80, 800, 600)
    assert scene.tool_label == "切换到「记事本」"
    # 站到窗口右上角内侧（790,190）左边 300、下边 96，纵向上被站姿安全边距夹住
    assert scene.walk_target == (490, 340)

    scene.handle_trajectory(
        {"kind": "open_file", "payload": {"target": "C:\\tmp\\a.txt"}}, now=1008.0
    )
    assert scene.tool_label == "打开 a.txt"


def test_trajectory_ignored_outside_working_state() -> None:
    scene = _scene()
    scene.handle_trajectory({"kind": "click", "payload": {"x": 10, "y": 10}}, now=1001.0)
    assert scene.trace_count == 0 and scene.walk_target is None and not scene.rings


# —— 真实轨迹：浏览器 ——


def test_headless_browser_maps_viewport_box_into_stage() -> None:
    scene = _working_scene()
    scene.handle_trajectory(
        {
            "kind": "browser_navigate",
            "payload": {"target": "https://www.bing.com/", "viewport": {"w": 1280, "h": 800}},
        },
        now=1001.0,
    )
    assert scene.stage is not None
    assert scene.stage.kind == "headless"
    assert scene.tool_label == "打开网页 www.bing.com"
    stage = scene.stage.rect
    assert stage.w <= VIEW.w * 0.44 + 0.001 and stage.x + stage.w <= VIEW.w
    assert scene.walk_target is not None and scene.walk_target[0] > stage.x

    scene.handle_trajectory(
        {
            "kind": "browser_type",
            "payload": {
                "target": "input[name=q]",
                "viewport": {"w": 1280, "h": 800},
                "box": {"x": 420, "y": 180, "w": 520, "h": 44},
                "preview": "今天天气",
                "origin": None,
            },
        },
        now=1002.0,
    )
    assert scene.paper is not None and scene.paper.text == "今天天气"
    assert scene.tool_label == "填写网页"
    assert scene.box_focus is not None
    box = scene.box_focus[0]
    scale = stage.w / 1280.0
    assert abs(box.x - (stage.x + 420 * scale)) < 1e-6
    assert abs(box.w - 520 * scale) < 1e-6
    assert scene.walk_target is not None
    assert scene.rings and scene.rings[-1].kind == "browser"
    assert abs(scene.rings[-1].x - (box.x + box.w / 2.0)) < 1e-6


def test_headed_browser_uses_real_window_origin_for_stage_and_box() -> None:
    scene = _working_scene()
    scene.handle_trajectory(
        {
            "kind": "browser_click",
            "payload": {
                "target": "text=搜索",
                "viewport": {"w": 1000, "h": 600},
                "box": {"x": 10, "y": 20, "w": 100, "h": 40},
                "origin": {"x": 200, "y": 100},
            },
        },
        now=1001.0,
    )
    assert scene.stage is not None and scene.stage.kind == "headed"
    assert scene.stage.rect == Rect(200, 100, 1000, 600)
    assert scene.box_focus is not None and scene.box_focus[0] == Rect(210, 120, 100, 40)
    # 目标点 = 元素中心 (260, 140)；左侧 150 会靠左缘，改站右侧；纵向上夹到安全边距
    assert scene.walk_target == (410, 340)
    assert scene.tool_label == "点击网页元素"


def test_browser_select_key_hover_and_snapshot_labels() -> None:
    scene = _working_scene()
    scene.handle_trajectory({"kind": "browser_select", "payload": {"preview": "北京"}}, now=1001.0)
    assert scene.tool_label == "选择选项"
    scene.handle_trajectory({"kind": "browser_key", "payload": {"target": "Enter"}}, now=1002.0)
    assert scene.tool_label == "网页按键 Enter"
    scene.handle_trajectory({"kind": "browser_hover", "payload": {"target": "#x"}}, now=1003.0)
    assert scene.tool_label == "悬停元素"
    scene.handle_trajectory({"kind": "browser_snapshot", "payload": {}}, now=1004.0)
    # 快照没有映射方法名，落回默认
    assert scene.tool_label == "操作网页"


# —— 审批与问答 ——


def test_approval_bubble_and_click_returns_decide_command() -> None:
    scene = _working_scene()
    items = [
        {
            "approval_id": "a1",
            "tool_call_id": "c1",
            "tool": "run_command",
            "arguments": {"command": "rm -rf build", "cwd": "/tmp"},
            "reason": "命令可能修改文件",
        }
    ]
    scene.set_approvals(items, now=1001.0)
    assert scene.bubble is not None and scene.bubble.kind == "approval"
    assert scene.bubble.title == "需要你确认" and scene.bubble.pinned
    assert "run_command" in scene.bubble.text and "命令可能修改文件" in scene.bubble.text
    assert [button.action for button in scene.bubble.buttons] == ["approve", "deny"]
    assert scene.tool_label == "等待你的确认"

    approve = Region(
        "button", 0, 0, 10, 10, {"action": "approve", "call_id": "c1", "label": "允许"}
    )
    assert scene.click(approve) == {"cmd": "decide", "call_id": "c1", "approved": True}
    assert scene.bubble is None and scene.tool_label == "继续执行中"

    scene.set_approvals(items, now=1002.0)
    deny = Region("button", 0, 0, 10, 10, {"action": "deny", "call_id": "c1", "label": "拒绝"})
    assert scene.click(deny) == {"cmd": "decide", "call_id": "c1", "approved": False}
    assert scene.bubble is None and scene.tool_label == "正在停止"

    # 同一个 call 不重建气泡；换一个才重建；清空列表撤掉审批气泡
    scene.set_approvals(items, now=1003.0)
    first_bubble = scene.bubble
    scene.set_approvals(items, now=1004.0)
    assert scene.bubble is first_bubble
    scene.set_approvals([{**items[0], "tool_call_id": "c2"}], now=1005.0)
    assert scene.bubble is not first_bubble
    scene.set_approvals([], now=1006.0)
    assert scene.bubble is None and scene.tool_label == "继续执行中"

    # 非 working 状态不弹审批
    scene.mode = "idle"
    scene.set_approvals(items, now=1007.0)
    assert scene.bubble is None


def test_single_question_with_options_offers_buttons_and_click_answers() -> None:
    scene = _working_scene()
    scene.set_questions(
        [
            {
                "question_id": "q1",
                "questions": [
                    {
                        "question": "选哪个方案？",
                        "header": "方案",
                        "options": [{"label": "A", "description": "更快"}, {"label": "B"}],
                        "multi_select": False,
                    }
                ],
            }
        ],
        now=1001.0,
    )
    assert scene.bubble is not None and scene.bubble.kind == "question"
    assert scene.bubble.title == "方案"
    assert [button.action for button in scene.bubble.buttons] == ["answer_option", "answer_option"]
    assert scene.pending_question is not None
    assert scene.pending_question["count"] == 1 and scene.pending_question["option_mode"] is True

    option = Region(
        "button",
        0,
        0,
        10,
        10,
        {"action": "answer_option", "question_id": "q1", "answer": "A", "label": "A"},
    )
    cmd = scene.click(option)
    assert cmd == {"cmd": "answer", "question_id": "q1", "answers": ["A"]}
    assert scene.bubble is None


def test_free_text_and_multi_questions_expose_pending_question_for_input_bar() -> None:
    scene = _working_scene()
    scene.set_questions(
        [
            {
                "question_id": "q2",
                "questions": [{"question": "还有什么补充？", "header": "", "options": []}],
            }
        ],
        now=1001.0,
    )
    assert scene.bubble is not None and scene.bubble.title == "需要你的回答"
    assert scene.pending_question == {
        "question_id": "q2",
        "count": 1,
        "questions": [{"question": "还有什么补充？", "header": "", "options": []}],
        "option_mode": False,
    }
    assert "按 Alt+空格 输入回答" in scene.bubble.text

    scene.set_questions(
        [
            {
                "question_id": "q3",
                "questions": [
                    {"question": "第一题", "options": []},
                    {"question": "第二题", "options": []},
                ],
            }
        ],
        now=1002.0,
    )
    assert scene.bubble is not None and scene.bubble.title == "需要你回答 2 个问题"
    assert scene.pending_question is not None and scene.pending_question["count"] == 2
    assert "| 分隔 2 项" in scene.bubble.text

    scene.set_questions([], now=1003.0)
    assert scene.bubble is None and scene.pending_question is None


# —— 结束与通知 ——


def test_finish_turn_builds_result_or_error_bubble_and_clears_visuals() -> None:
    scene = _working_scene()
    scene.handle_trajectory({"kind": "click", "payload": {"x": 900, "y": 500}}, now=1001.0)
    scene.set_approvals(
        [{"tool_call_id": "c1", "tool": "app_control", "arguments": {}, "reason": ""}],
        now=1002.0,
    )
    scene.set_regions([Region("button", 0, 0, 10, 10, {"action": "approve", "call_id": "c1"})])

    scene.handle_agent_event(
        "agent/turn-end", {"reason": "completed", "text": "查到了"}, now=1010.0
    )
    assert scene.mode == "done" and not scene.working
    assert scene.bubble is not None and scene.bubble.kind == "result"
    assert scene.bubble.title == "完成了 · 1 项操作"
    assert scene.bubble.text == "查到了"
    assert scene.rings == [] and scene.focus is None and scene.stage is None
    assert scene.tool_name == "" and scene.tool_label == ""

    # 没有文字时用操作数兜底
    scene = _working_scene()
    scene.handle_trajectory({"kind": "click", "payload": {"x": 900, "y": 500}}, now=1001.0)
    scene.handle_trajectory({"kind": "click", "payload": {"x": 800, "y": 400}}, now=1002.0)
    scene.handle_agent_event("agent/turn-end", {"reason": "completed", "text": ""}, now=1010.0)
    assert scene.bubble is not None and scene.bubble.text == "已执行 2 项操作。"

    scene = _working_scene()
    scene.handle_agent_event("agent/turn-end", {"reason": "completed", "text": ""}, now=1010.0)
    assert scene.bubble is not None and scene.bubble.title == "完成了"
    assert scene.bubble.text == "（模型没有返回文字内容）"


def test_finish_turn_aborted_blocked_and_error_reasons() -> None:
    scene = _working_scene()
    scene.handle_agent_event("agent/turn-end", {"reason": "aborted", "text": ""}, now=1005.0)
    assert scene.mode == "error"
    assert scene.bubble is not None and (scene.bubble.kind, scene.bubble.title) == (
        "error",
        "已叫停",
    )
    assert scene.bubble.text == "已按你的要求停止本轮执行。"

    scene = _working_scene()
    scene.handle_agent_event(
        "agent/turn-end", {"reason": "error", "cancel_cause": "user"}, now=1005.0
    )
    assert scene.bubble is not None and scene.bubble.title == "已叫停"

    scene = _working_scene()
    scene.handle_agent_event("agent/turn-end", {"reason": "blocked", "text": ""}, now=1005.0)
    assert scene.bubble is not None and scene.bubble.title == "被拦下了"

    scene = _working_scene()
    scene.handle_agent_event("agent/turn-end", {"reason": "error", "text": ""}, now=1005.0)
    assert scene.bubble is not None and scene.bubble.title == "这一轮没跑完"
    assert scene.bubble.text == "结束原因：error"


def test_fail_and_notice_bubbles_expire() -> None:
    scene = _working_scene()
    scene.fail("连不上后端", now=1010.0)
    assert scene.mode == "error" and scene.paper is None
    assert scene.bubble is not None and scene.bubble.text == "连不上后端"
    assert scene.bubble.expires_at == 1010.0 + 12.0

    scene = _working_scene()
    scene.handle_agent_event("agent/notice", {"text": "已切换方案"}, now=1011.0)
    assert scene.bubble is not None and scene.bubble.kind == "info"
    assert scene.bubble.title == "提示" and scene.bubble.text == "已切换方案"
    scene.tick(now=1011.0 + 5.0)
    assert scene.bubble is None


# —— 时间推进与交互 ——


def test_tick_walks_to_target_expires_overlays_and_advances_paper() -> None:
    scene = _working_scene()
    scene.handle_trajectory({"kind": "click", "payload": {"x": 900, "y": 500}}, now=1001.0)
    scene.tick(now=1003.0)  # dt 被夹到 0.25s，移动不超过 350px
    assert scene.walk_target is not None
    for step in range(1, 20):
        scene.tick(now=1003.0 + step * 0.25)
    assert scene.walk_target is None
    assert (scene.pet_x, scene.pet_y) == (600, 596)
    assert scene.facing == -1  # 从右侧走向左侧

    scene.tick(now=1003.0 + 1.0)
    assert scene.rings == []  # 圆环过了 RING_SEC

    scene.handle_agent_event("agent/notice", {"text": "提示"}, now=2000.0)
    assert scene.bubble is not None
    scene.tick(now=2000.0 + 5.0)
    assert scene.bubble is None

    scene.handle_trajectory({"kind": "type", "payload": {"text": "abc", "chars": 3}}, now=3000.0)
    for step in range(1, 20):
        scene.tick(now=3000.0 + step * 0.25)
    assert scene.paper is None  # 打完后 2.2s 清掉

    scene.handle_trajectory(
        {
            "kind": "focus_window",
            "payload": {"title": "记事本", "x": 0, "y": 0, "width": 800, "height": 600},
        },
        now=4000.0,
    )
    scene.tick(now=4000.0 + FOCUS_SEC + 0.1)
    assert scene.focus is None

    scene.handle_trajectory(
        {
            "kind": "browser_click",
            "payload": {
                "box": {"x": 1, "y": 1, "w": 10, "h": 10},
                "viewport": {"w": 100, "h": 100},
            },
        },
        now=5000.0,
    )
    scene.tick(now=5000.0 + BOX_FOCUS_SEC + 0.1)
    assert scene.box_focus is None


def test_frame_interval_reflects_activity() -> None:
    scene = _scene()
    assert scene.frame_interval() == 0.25
    scene = _working_scene()
    assert scene.frame_interval() == 0.12
    scene.handle_trajectory({"kind": "type", "payload": {"text": "abc", "chars": 3}}, now=1001.0)
    scene.handle_trajectory({"kind": "click", "payload": {"x": 900, "y": 500}}, now=1001.0)
    # 圆环/行走优先
    assert scene.frame_interval() == 0.045
    scene.rings = []
    scene.walk_target = None
    assert scene.frame_interval() == 0.05  # 正在打字


def test_regions_hit_testing_menu_and_dismiss_click() -> None:
    scene = _working_scene()
    scene.set_regions(
        [
            Region("bubble", 100, 100, 200, 100),
            Region("button", 120, 160, 60, 30, {"action": "dismiss", "call_id": "c1"}),
        ]
    )
    assert scene.hit(150, 170) is not None and scene.hit(150, 170).name == "button"
    assert scene.hit(105, 105) is not None and scene.hit(105, 105).name == "bubble"
    assert scene.hit(10, 10) is None

    scene.bubble = Bubble(kind="approval", title="t", text="x")
    assert scene.click(Region("button", 0, 0, 1, 1, {"action": "dismiss"})) is None
    assert scene.bubble is None
    assert scene.dismiss_bubble() is False

    scene.open_menu(
        500, 500, [MenuItem("workbench", "打开工作台"), MenuItem("quit", "退出桌宠")], 1001.0
    )
    assert scene.menu is not None
    scene.set_regions([Region("menu", 500, 500, 180, 80, {"action": "quit", "index": 1})])
    assert scene.update_hover(520, 560) is True
    assert scene.menu is not None and scene.menu.hover == 1
    assert scene.update_hover(520, 560) is False
    assert scene.click(Region("menu", 0, 0, 1, 1, {"action": "quit"})) == {
        "cmd": "menu",
        "action": "quit",
    }
    assert scene.menu is None and scene.close_menu() is False


def test_move_pet_and_set_view_keep_pet_inside_screen() -> None:
    scene = _scene()
    scene.move_pet(-500, 5000)
    assert (scene.pet_x, scene.pet_y) == (160, 1050)
    assert scene.pet_x == 160 and scene.pet_y == VIEW.h - 30
    scene.move_pet(900, 500)
    assert (scene.pet_x, scene.pet_y) == (900, 500) and scene.walk_target is None
    scene.set_view(Rect(0, 0, 800, 600))
    assert scene.pet_x <= 800 - 160 and scene.pet_y <= 600 - 30


def test_anchor_places_pet_stage_and_progress_on_primary_monitor() -> None:
    """多屏（副屏在左侧）：虚拟桌面 3840 宽，但站位/舞台要落在主屏 0..1920 内。"""
    view = Rect(-1920, 0, 3840, 1082)
    anchor = Rect(0, 0, 1920, 1080)
    scene = Scene(view, now=1000.0, anchor=anchor)
    assert (scene.pet_x, scene.pet_y) == (1920 - 210, 1080 - 46)
    scene.start_task("打开网页", now=1000.0)
    scene.handle_trajectory(
        {
            "kind": "browser_navigate",
            "payload": {"target": "https://example.com/", "viewport": {"w": 1280, "h": 800}},
        },
        now=1001.0,
    )
    assert scene.stage is not None
    stage = scene.stage.rect
    assert anchor.x <= stage.x and stage.x + stage.w <= anchor.x + anchor.w
    assert scene.walk_target is not None and anchor.x <= scene.walk_target[0] <= anchor.x + anchor.w
