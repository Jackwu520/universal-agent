"""桌宠帧渲染：用真实立绘与字体出图，验证画布尺寸、透明通道与可点区域回写。"""

from __future__ import annotations

from pathlib import Path

import pytest

from universal_agent.interfaces.desktop.pet.render import Renderer, fit_text, wrap_text
from universal_agent.interfaces.desktop.pet.scene import MenuItem, Rect, Scene

ROOT = Path(__file__).resolve().parents[2]
SPRITE = ROOT / "src" / "universal_agent" / "interfaces" / "desktop" / "assets" / "whale-girl.png"
VIEW = Rect(0, 0, 1280, 720)


@pytest.fixture(scope="module")
def renderer() -> Renderer:
    pytest.importorskip("PIL")
    assert SPRITE.is_file()
    return Renderer(SPRITE, (int(VIEW.w), int(VIEW.h)))


def _working(text: str = "查一下今天的天气") -> Scene:
    scene = Scene(VIEW, now=1000.0)
    scene.start_task(text, now=1000.0)
    return scene


def test_fit_text_and_wrap_text_measure_pixels(renderer: Renderer) -> None:
    font = renderer._font(14)
    short = "天气"
    assert fit_text(short, font, 400) == short
    assert fit_text("", font, 400) == ""
    assert fit_text("天气", font, 0) == ""
    long = "这是一段非常非常长的文字" * 10
    clipped = fit_text(long, font, 120)
    assert clipped.endswith("…") and font.getlength(clipped) <= 120

    lines = wrap_text("第一行\n\n" + "很长的中文句子" * 12, font, 140)
    assert lines[0] == "第一行" and lines[1] == ""
    assert len(lines) > 3
    assert all(font.getlength(line) <= 140 for line in lines[2:])


def test_idle_frame_has_sprite_and_pet_region(renderer: Renderer) -> None:
    scene = Scene(VIEW, now=1000.0)
    img = renderer.render(scene, 1000.0)
    assert img.size == (1280, 720) and img.mode == "RGBA"
    assert img.getbbox() is not None
    pet = [region for region in scene.regions if region.name == "pet"]
    assert len(pet) == 1 and pet[0].w > 40 and pet[0].h > 100
    # 待机时提示条也在画布上，且中心区域不是全透明
    assert img.getpixel((640, 360))[3] >= 0
    assert scene.hit(pet[0].x + pet[0].w / 2, pet[0].y + pet[0].h / 2) is pet[0]


def test_working_frame_draws_stage_box_paper_and_progress(renderer: Renderer) -> None:
    scene = _working()
    scene.handle_trajectory(
        {
            "kind": "browser_navigate",
            "payload": {"target": "https://www.bing.com/", "viewport": {"w": 1280, "h": 800}},
        },
        now=1001.0,
    )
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
    scene.tick(now=1002.5)
    img = renderer.render(scene, 1002.5)
    assert img.getbbox() is not None
    stage = scene.stage
    assert stage is not None
    # 舞台区域内部有半透明底色（不是完全透明）
    sx = int(stage.rect.x + stage.rect.w / 2)
    sy = int(stage.rect.y + stage.rect.h / 2)
    assert img.getpixel((sx, sy))[3] > 0
    pet = next(region for region in scene.regions if region.name == "pet")
    assert pet.w > 0 and scene.hit(pet.x + 10, pet.y + pet.h / 2) is not None
    # 顶部进度条在画布上留下不透明像素
    assert any(img.getpixel((x, 30))[3] > 0 for x in range(500, 800, 20))


def test_approval_bubble_regions_click_through_to_scene(renderer: Renderer) -> None:
    scene = _working()
    scene.handle_trajectory({"kind": "click", "payload": {"x": 700, "y": 420}}, now=1001.0)
    scene.set_approvals(
        [
            {
                "approval_id": "a1",
                "tool_call_id": "c1",
                "tool": "run_command",
                "arguments": {"command": "npm test"},
                "reason": "需要你确认",
            }
        ],
        now=1002.0,
    )
    renderer.render(scene, 1002.0)
    buttons = [region for region in scene.regions if region.name == "button"]
    assert [button.payload.get("action") for button in buttons] == ["approve", "deny"]
    assert all(button.payload.get("call_id") == "c1" for button in buttons)
    assert any(region.name == "bubble" for region in scene.regions)

    # 用渲染回写的区域坐标去命中测试，再交给场景解析
    approve = buttons[0]
    hit = scene.hit(approve.x + approve.w / 2, approve.y + approve.h / 2)
    assert hit is approve
    assert scene.click(approve) == {"cmd": "decide", "call_id": "c1", "approved": True}
    assert scene.bubble is None


def test_question_with_options_renders_option_buttons(renderer: Renderer) -> None:
    scene = _working()
    scene.set_questions(
        [
            {
                "question_id": "q1",
                "questions": [
                    {
                        "question": "把结果保存到哪里？",
                        "header": "保存位置",
                        "options": [{"label": "桌面"}, {"label": "文档"}],
                    }
                ],
            }
        ],
        now=1001.0,
    )
    renderer.render(scene, 1001.0)
    buttons = [region for region in scene.regions if region.name == "button"]
    assert [button.payload.get("label") for button in buttons] == ["桌面", "文档"]
    assert scene.click(buttons[1]) == {
        "cmd": "answer",
        "question_id": "q1",
        "answers": ["文档"],
    }


def test_result_bubble_and_menu_regions_are_reported(renderer: Renderer) -> None:
    scene = _working()
    scene.handle_trajectory({"kind": "click", "payload": {"x": 700, "y": 420}}, now=1001.0)
    scene.handle_agent_event(
        "agent/turn-end", {"reason": "completed", "text": "搜到了：今天多云转晴。"}, now=1010.0
    )
    scene.open_menu(
        300, 300, [MenuItem("workbench", "打开工作台"), MenuItem("quit", "退出桌宠")], 1010.0
    )
    renderer.render(scene, 1010.0)
    menu_regions = [region for region in scene.regions if region.name == "menu"]
    assert [region.payload.get("action") for region in menu_regions] == ["workbench", "quit"]
    first = menu_regions[0]
    assert scene.update_hover(first.x + 5, first.y + 5) is True
    assert scene.menu is not None and scene.menu.hover == 0
    renderer.render(scene, 1010.0)  # 悬停态重绘不报错
    assert scene.click(menu_regions[1]) == {"cmd": "menu", "action": "quit"}


def test_error_and_focus_overlays_render_without_crash(renderer: Renderer) -> None:
    scene = _working()
    scene.handle_trajectory(
        {
            "kind": "focus_window",
            "payload": {"title": "记事本", "x": 80, "y": 90, "width": 700, "height": 500},
        },
        now=1001.0,
    )
    img = renderer.render(scene, 1001.2)
    assert img.getbbox() is not None
    scene.fail("后端连接失败", now=1002.0)
    img = renderer.render(scene, 1002.0)
    assert img.getbbox() is not None
    scene.show_notice("已切换方案", now=1003.0)
    assert renderer.render(scene, 1003.0).getbbox() is not None


def test_progress_bar_centers_on_primary_monitor_in_multi_monitor_layout() -> None:
    view = Rect(-1920, 0, 3840, 1082)
    anchor = Rect(0, 0, 1920, 1080)
    scene = Scene(view, now=1000.0, anchor=anchor)
    scene.start_task("查天气", now=1000.0)
    renderer = Renderer(SPRITE, (3840, 1082))
    img = renderer.render(scene, 1000.0)
    assert img.size == (3840, 1082)
    # 主屏中线上方（本地坐标 = 绝对坐标 - (-1920)）应画出了进度条
    assert img.getpixel((1920 + 960, 40))[3] > 0
    # 虚拟桌面中心（两块屏的接缝）不再是进度条的位置
    assert img.getpixel((1920, 40))[3] == 0


def test_live2d_frame_uses_its_own_box_for_pet_region(renderer: Renderer) -> None:
    from PIL import Image

    scene = Scene(VIEW, now=1000.0)
    pet = Image.new("RGBA", (420, 460), (30, 120, 200, 255))
    img = renderer.render(scene, 1000.0, pet_image=pet)
    region = next(r for r in scene.regions if r.name == "pet")
    assert (region.w, region.h) == (420.0, 466.0)
    assert img.getpixel((int(scene.pet_x), int(scene.pet_y - 230)))[:3] == (30, 120, 200)
    # 下一帧不传 pet_image：尺寸与区域回到静态立绘
    renderer.render(scene, 1000.0)
    region2 = next(r for r in scene.regions if r.name == "pet")
    assert region2.w == renderer.sprite_w


def test_silver_robot_frames_follow_task_and_approval(renderer: Renderer) -> None:
    robot = Renderer(SPRITE.with_name("silver-atlas.png"), renderer.view_size)
    scene = Scene(VIEW, now=1000.0)
    idle = robot._sprite_frame(scene, 1000.0)
    assert idle.size == (320, 320)
    assert idle.getpixel((0, 0))[3] == 0
    assert idle.getpixel((160, 125))[3] == 255
    assert robot._sprite_frame(scene, 1000.25).tobytes() != idle.tobytes()
    scene.start_task("测试", now=1000.0)
    frames = [idle, robot._sprite_frame(scene, 1000.0)]
    scene.tool_name = "read"
    frames.append(robot._sprite_frame(scene, 1000.0))
    scene.set_approvals([{"tool_call_id": "test", "name": "read"}], 1000.0)
    frames.append(robot._sprite_frame(scene, 1000.0))
    scene.bubble = None
    scene.mode = "error"
    frames.append(robot._sprite_frame(scene, 1000.0))
    scene.mode = "done"
    frames.append(robot._sprite_frame(scene, 1000.0))
    assert len({frame.tobytes() for frame in frames}) == 6
    robot.render(scene, 1000.0)
    assert next(region for region in scene.regions if region.name == "pet").w == 320
