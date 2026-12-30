"""桌宠帧渲染：把 `Scene` 画成一帧 RGBA 覆盖层图像，并把可点区域写回场景。

只依赖 Pillow（可选依赖；缺了由 `app.py` 明确报错，不静默不出图）。
输入坐标全是绝对屏幕坐标；画布本地坐标 = 绝对坐标 - `view` 原点。
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from universal_agent.interfaces.desktop.pet.scene import Bubble, Region, Scene

# 配色：深蓝墨色 + 青绿强调（与工作台角色模式同一家族）。
_INK = (15, 23, 42, 255)
_INK_SOFT = (51, 65, 85, 255)
_MUTED = (148, 163, 184, 255)
_SLATE = (100, 116, 139, 255)
_ACCENT = (13, 148, 136, 255)
_ACCENT_BRIGHT = (45, 212, 191, 255)
_CYAN = (56, 189, 248, 255)
_AMBER = (217, 119, 6, 255)
_AMBER_BRIGHT = (245, 158, 11, 255)
_RED = (220, 38, 38, 255)
_RED_SOFT = (254, 242, 242, 250)
_PAPER = (255, 249, 235, 252)
_PAPER_LINE = (226, 217, 196, 255)
_PEN = (30, 58, 138, 255)
_WHITE = (255, 255, 255, 255)

_BUBBLE_STYLE: dict[str, dict[str, Any]] = {
    "info": {"bg": (255, 255, 255, 245), "border": (203, 213, 225, 255), "title": _INK},
    "result": {"bg": (255, 255, 255, 248), "border": (148, 163, 184, 255), "title": _ACCENT},
    "error": {"bg": _RED_SOFT, "border": (248, 113, 113, 255), "title": _RED},
    "approval": {"bg": (255, 251, 235, 250), "border": _AMBER_BRIGHT, "title": (146, 64, 14, 255)},
    "question": {"bg": (240, 249, 255, 250), "border": _CYAN, "title": (3, 105, 161, 255)},
}


def _font_file(bold: bool) -> str | None:
    windir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    names = (
        ("msyhbd.ttc", "msyhbd.ttf", "simhei.ttf", "seguisb.ttf")
        if bold
        else ("msyh.ttc", "msyh.ttf", "simhei.ttf", "segoeui.ttf")
    )
    for name in names:
        candidate = windir / name
        if candidate.is_file():
            return str(candidate)
    for root in (
        Path("/usr/share/fonts/truetype/dejavu"),
        Path("/usr/share/fonts/opentype/noto"),
        Path("/usr/share/fonts/truetype/noto"),
    ):
        if not root.is_dir():
            continue
        for pattern in ("*CJK*", "DejaVuSans*.ttf", "NotoSans*.ttf"):
            matches = sorted(root.glob(pattern))
            if matches:
                return str(matches[0])
    return None


def fit_text(text: str, font: Any, max_w: float) -> str:
    """超宽截断并补省略号（按实际像素宽度量，不按字符数猜）。"""
    if max_w <= 0 or not text:
        return ""
    if font.getlength(text) <= max_w:
        return text
    ellipsis = "…"
    ellipsis_w = font.getlength(ellipsis)
    if ellipsis_w > max_w:
        return ""
    out = ""
    for ch in text:
        if font.getlength(out + ch) + ellipsis_w > max_w:
            break
        out += ch
    return out + ellipsis


def wrap_text(text: str, font: Any, max_w: float) -> list[str]:
    """逐字符贪心换行：中文没有空格，按词换行会把整句撑出气泡。"""
    lines: list[str] = []
    for raw in text.splitlines() or [""]:
        if not raw:
            lines.append("")
            continue
        current = ""
        for ch in raw:
            if current and font.getlength(current + ch) > max_w:
                lines.append(current)
                current = ch
            else:
                current += ch
        lines.append(current)
    return lines


class Renderer:
    """把场景画成帧。持有立绘与字体的缓存，不持有任何场景状态。"""

    SPRITE_H = 320

    def __init__(self, sprite_path: Path, view_size: tuple[int, int]) -> None:
        self.view_size = view_size
        sprite = Image.open(sprite_path).convert("RGBA")
        # 与 frontend/e2e/export_silver.py 同步。普通立绘仍然只加载单帧。
        self._atlas: Image.Image | None = None
        if sprite_path.name == "silver-atlas.png":
            self._atlas = sprite
            sprite = sprite.crop((0, 0, self.SPRITE_H, self.SPRITE_H))
        scale = self.SPRITE_H / float(sprite.height)
        width = max(1, round(sprite.width * scale))
        self.sprite = sprite.resize((width, self.SPRITE_H), Image.Resampling.LANCZOS)
        self.sprite_flip = self.sprite.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        self.sprite_w = float(self.sprite.width)
        self.sprite_h = float(self.sprite.height)
        # 当前帧生效的桌宠盒尺寸（Live2D 模式由外部帧决定，默认回退静态立绘）
        self._pet_w = self.sprite_w
        self._pet_h = self.sprite_h
        self._live2d = False
        self._fonts: dict[tuple[int, bool], Any] = {}
        self._font_files = {False: _font_file(False), True: _font_file(True)}

    # —— 字体 ——

    def _font(self, size: int, bold: bool = False) -> Any:
        key = (size, bold)
        cached = self._fonts.get(key)
        if cached is not None:
            return cached
        path = self._font_files.get(bold) or self._font_files.get(False)
        font: Any
        if path:
            try:
                font = ImageFont.truetype(path, size)
            except OSError:
                font = ImageFont.load_default()
        else:
            font = ImageFont.load_default()
        self._fonts[key] = font
        return font

    # —— 入口 ——

    def render(
        self,
        scene: Scene,
        now: float,
        *,
        pet_image: Image.Image | None = None,
    ) -> Image.Image:
        """把场景画成一帧。`pet_image` 给定时用它（Live2D 帧）顶替静态立绘层。"""
        view = scene.view
        ox, oy = view.x, view.y
        width, height = max(1, round(view.w)), max(1, round(view.h))
        img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        regions: list[Region] = []
        self._live2d = pet_image is not None
        if pet_image is not None:
            self._pet_w, self._pet_h = float(pet_image.width), float(pet_image.height)
        else:
            self._pet_w, self._pet_h = self.sprite_w, self.sprite_h

        if scene.working and scene.stage is not None and scene.stage.kind == "headless":
            self._draw_stage(draw, scene, ox, oy)
        if scene.focus is not None:
            self._draw_focus(draw, scene, now, ox, oy)
        if scene.working and scene.box_focus is not None and scene.stage is not None:
            if scene.stage.kind == "headless":
                self._draw_box_focus(draw, scene, now, ox, oy)
        self._draw_trail(draw, scene, ox, oy)

        pet_box = self._draw_pet(img, draw, scene, now, ox, oy, pet_image)
        regions.append(Region("pet", *pet_box))
        if scene.paper is not None:
            self._draw_paper(draw, scene, now, ox, oy)
        self._draw_rings(draw, scene, now, ox, oy)
        regions.extend(self._draw_bubble(draw, scene, now, ox, oy))
        if scene.menu is not None:
            regions.extend(self._draw_menu(draw, scene, ox, oy))
        if scene.working:
            self._draw_progress(draw, scene, now)
        scene.set_regions(regions)
        return img

    # —— 各图层 ——

    def _draw_stage(self, draw: ImageDraw.ImageDraw, scene: Scene, ox: float, oy: float) -> None:
        stage = scene.stage
        if stage is None:
            return
        r = stage.rect
        x0, y0 = r.x - ox, r.y - oy
        x1, y1 = x0 + r.w, y0 + r.h
        draw.rounded_rectangle(
            (x0, y0, x1, y1),
            radius=14,
            fill=(248, 250, 252, 26),
            outline=(148, 163, 184, 150),
            width=2,
        )
        bar_h = 30.0
        draw.rounded_rectangle((x0, y0, x1, y0 + bar_h), radius=14, fill=(15, 23, 42, 205))
        draw.rectangle((x0, y0 + bar_h - 12, x1, y0 + bar_h), fill=(15, 23, 42, 205))
        for index, color in enumerate(((248, 113, 113), (251, 191, 36), (74, 222, 128))):
            cx = x0 + 18 + index * 15
            draw.ellipse((cx - 4, y0 + 11, cx + 4, y0 + 19), fill=(*color, 230))
        font = self._font(12, False)
        label = fit_text(stage.url or "无头浏览器", font, r.w - 108)
        draw.text((x0 + 64, y0 + 8), label, font=font, fill=(226, 232, 240, 236))
        chip_font = self._font(11, False)
        chip = "无头浏览器 · 实时映射"
        chip_w = chip_font.getlength(chip) + 18
        chip_x = (x0 + x1) / 2.0 - chip_w / 2.0
        chip_y = y1 + 6.0
        draw.rounded_rectangle(
            (chip_x, chip_y, chip_x + chip_w, chip_y + 20),
            radius=10,
            fill=(15, 23, 42, 190),
        )
        draw.text((chip_x + 9, chip_y + 3), chip, font=chip_font, fill=(203, 213, 225, 235))

    def _draw_focus(
        self, draw: ImageDraw.ImageDraw, scene: Scene, now: float, ox: float, oy: float
    ) -> None:
        focus = scene.focus
        if focus is None:
            return
        t = min(1.0, max(0.0, (now - focus.start) / 2.4))
        alpha = int(220 * (1.0 - t))
        if alpha <= 0:
            return
        r = focus.rect
        x0, y0 = r.x - ox, r.y - oy
        draw.rounded_rectangle(
            (x0 + 2, y0 + 2, x0 + r.w - 2, y0 + r.h - 2),
            radius=12,
            outline=(245, 158, 11, alpha),
            width=3,
        )
        font = self._font(12, True)
        label = fit_text(f"当前窗口：{focus.title}", font, min(360.0, r.w - 40))
        chip_w = font.getlength(label) + 20
        chip_h = 24.0
        chip_x, chip_y = x0 + 12, y0 + 10
        draw.rounded_rectangle(
            (chip_x, chip_y, chip_x + chip_w, chip_y + chip_h),
            radius=8,
            fill=(15, 23, 42, min(225, alpha + 30)),
        )
        draw.text(
            (chip_x + 10, chip_y + 4), label, font=font, fill=(253, 230, 138, min(255, alpha + 40))
        )

    def _draw_box_focus(
        self, draw: ImageDraw.ImageDraw, scene: Scene, now: float, ox: float, oy: float
    ) -> None:
        if scene.box_focus is None:
            return
        rect, start = scene.box_focus
        t = min(1.0, max(0.0, (now - start) / 1.6))
        alpha = int(210 * (1.0 - t))
        if alpha <= 0:
            return
        x0, y0 = rect.x - ox, rect.y - oy
        x1, y1 = x0 + max(rect.w, 10.0), y0 + max(rect.h, 10.0)
        draw.rounded_rectangle(
            (x0 - 2, y0 - 2, x1 + 2, y1 + 2), radius=6, outline=(56, 189, 248, alpha), width=2
        )

    def _draw_trail(self, draw: ImageDraw.ImageDraw, scene: Scene, ox: float, oy: float) -> None:
        target = scene.walk_target
        if target is None:
            return
        sx, sy = scene.pet_x - ox, scene.pet_y - 60.0 - oy
        tx, ty = target[0] - ox, target[1] - 40.0 - oy
        dx, dy = tx - sx, ty - sy
        dist = math.hypot(dx, dy)
        if dist < 1:
            return
        ux, uy = dx / dist, dy / dist
        pos = 0.0
        while pos < dist:
            end = min(dist, pos + 12.0)
            draw.line(
                (sx + ux * pos, sy + uy * pos, sx + ux * end, sy + uy * end),
                fill=(45, 212, 191, 120),
                width=3,
            )
            pos += 22.0

    @staticmethod
    def _composite_clipped(img: Image.Image, src: Image.Image, left: float, top: float) -> None:
        """把 `src` 叠到 `img` 的 `(left, top)`，超出画布的部分裁掉（`alpha_composite` 不允许越界）。"""
        x0, y0 = round(left), round(top)
        dx0, dy0 = max(0, x0), max(0, y0)
        dx1, dy1 = min(img.width, x0 + src.width), min(img.height, y0 + src.height)
        if dx1 <= dx0 or dy1 <= dy0:
            return
        crop = src
        if (dx0, dy0, dx1, dy1) != (x0, y0, x0 + src.width, y0 + src.height):
            crop = src.crop((dx0 - x0, dy0 - y0, dx1 - x0, dy1 - y0))
        img.alpha_composite(crop, (dx0, dy0))

    def _sprite_frame(self, scene: Scene, now: float) -> Image.Image:
        if self._atlas is None:
            return self.sprite_flip if scene.facing > 0 else self.sprite
        if scene.bubble and scene.bubble.kind in {"approval", "question"}:
            row = 3
        elif scene.mode == "working":
            row = 2 if scene.tool_name else 1
        else:
            row = {"idle": 0, "error": 4, "done": 5}[scene.mode]
        # 往返采样避免动作跳变，待机时每个周期眨一次眼。
        step = int(now * (4 if row == 0 else 8)) % 14
        col = min(step, 14 - step)
        size = self.SPRITE_H
        x, y = col * size, row * size
        frame = self._atlas.crop((x, y, x + size, y + size))
        return frame.transpose(Image.Transpose.FLIP_LEFT_RIGHT) if scene.facing > 0 else frame

    def _draw_pet(
        self,
        img: Image.Image,
        draw: ImageDraw.ImageDraw,
        scene: Scene,
        now: float,
        ox: float,
        oy: float,
        pet_image: Image.Image | None = None,
    ) -> tuple[float, float, float, float]:
        hop = 0.0
        if scene.walk_target is not None:
            hop = abs(math.sin(now * 13.0)) * 8.0
            bob = math.sin(now * 26.0) * 2.0
        elif scene.mode == "working":
            bob = math.sin(now * 2.6) * 1.6
        else:
            bob = math.sin(now * 1.7) * 2.6
        w, h = self._pet_w, self._pet_h
        feet_x = scene.pet_x - ox
        feet_y = scene.pet_y - oy
        left = feet_x - w / 2.0
        top = feet_y - h - hop + bob
        if pet_image is not None:
            # Live2D 帧自带纸笔/桌面投影，脚下不再额外画椭圆
            self._composite_clipped(img, pet_image, left, top)
        else:
            shadow_w = w * 0.6 * (1.0 - min(hop, 8.0) / 36.0)
            draw.ellipse(
                (feet_x - shadow_w / 2.0, feet_y - 9.0, feet_x + shadow_w / 2.0, feet_y + 9.0),
                fill=(15, 23, 42, 44),
            )
            sprite = self._sprite_frame(scene, now)
            self._composite_clipped(img, sprite, left, top)
        return (
            scene.pet_x - w / 2.0,
            scene.pet_y - h - 6.0,
            w,
            h + 6.0,
        )

    def _draw_paper(
        self, draw: ImageDraw.ImageDraw, scene: Scene, now: float, ox: float, oy: float
    ) -> None:
        paper = scene.paper
        if paper is None:
            return
        pw, ph = 178.0, 120.0
        if self._live2d:
            # Live2D 立绘自带桌面纸笔：输入纸改放到她左侧（左边放不下才换右侧），
            # 不再叠在模型自带的纸上。
            left = scene.pet_x - self._pet_w / 2.0 - pw - 10.0
            if left < scene.view.x + 12.0:
                left = scene.pet_x + self._pet_w / 2.0 + 10.0
            top = scene.pet_y - self._pet_h + 132.0
        else:
            left = scene.pet_x + 54.0
            if left + pw > scene.view.x + scene.view.w - 12.0:
                left = scene.pet_x - 54.0 - pw
            top = scene.pet_y - 244.0
        left = min(
            max(left, scene.view.x + 12.0),
            scene.view.x + scene.view.w - pw - 12.0,
        )
        top = min(
            max(top, scene.view.y + 88.0),
            scene.view.y + scene.view.h - ph - 60.0,
        )
        x0, y0 = left - ox, top - oy
        x1, y1 = x0 + pw, y0 + ph
        # 投影 + 纸张
        draw.rounded_rectangle((x0 + 4, y0 + 5, x1 + 4, y1 + 5), radius=8, fill=(15, 23, 42, 40))
        draw.rounded_rectangle(
            (x0, y0, x1, y1), radius=8, fill=_PAPER, outline=_PAPER_LINE, width=2
        )
        for line_y in (y0 + 30, y0 + 54, y0 + 78, y0 + 102):
            draw.line((x0 + 10, line_y, x1 - 10, line_y), fill=_PAPER_LINE, width=1)
        # 逐字内容：只画最近 4 行（纸就这么大）
        font = self._font(15, False)
        lines = wrap_text(paper.visible_text(), font, pw - 26.0)
        visible = lines[-4:]
        for index, line in enumerate(visible):
            draw.text((x0 + 12, y0 + 8 + index * 24), line, font=font, fill=(30, 41, 59, 255))
        # 笔：写的时候笔尖轻微抖动
        wobble = math.sin(now * 18.0) * 3.0 if paper.typing else 0.0
        tip_x = x1 - 26.0 + wobble
        tip_y = y1 - 22.0
        draw.line((tip_x + 16, tip_y - 22, tip_x, tip_y), fill=_PEN, width=6)
        draw.polygon(
            [(tip_x, tip_y), (tip_x + 5, tip_y - 6), (tip_x + 6, tip_y + 1)],
            fill=(15, 23, 42, 255),
        )

    def _draw_rings(
        self, draw: ImageDraw.ImageDraw, scene: Scene, now: float, ox: float, oy: float
    ) -> None:
        for ring in scene.rings:
            t = (now - ring.start) / 0.9
            if t < 0.0 or t >= 1.0:
                continue
            cx, cy = ring.x - ox, ring.y - oy
            radius = 10.0 + 34.0 * t
            alpha = int(255 * (1.0 - t))
            color = _CYAN if ring.kind == "browser" else _ACCENT_BRIGHT
            if ring.kind == "scroll":
                color = _AMBER_BRIGHT
            draw.ellipse(
                (cx - radius, cy - radius, cx + radius, cy + radius),
                outline=(*color[:3], alpha),
                width=3,
            )
            core = 4.0 * (1.0 - t * 0.5)
            draw.ellipse(
                (cx - core, cy - core, cx + core, cy + core),
                fill=(*color[:3], min(255, alpha + 40)),
            )

    def _draw_bubble(
        self, draw: ImageDraw.ImageDraw, scene: Scene, now: float, ox: float, oy: float
    ) -> list[Region]:
        bubble: Bubble | None = scene.bubble
        if bubble is None:
            return []
        style = _BUBBLE_STYLE.get(bubble.kind, _BUBBLE_STYLE["info"])
        max_w = min(460.0, max(240.0, scene.view.w * 0.42))
        pad = 16.0
        title_font = self._font(16, True)
        text_font = self._font(14, False)
        btn_font = self._font(14, True)
        text_w = max_w - pad * 2.0 - 6.0
        lines = wrap_text(bubble.text, text_font, text_w)
        max_lines = 8 if bubble.kind == "result" else 6
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            lines[-1] = fit_text(lines[-1] + "…", text_font, text_w)
        line_h = 21.0
        content_w = max(
            [title_font.getlength(bubble.title)]
            + [text_font.getlength(line) for line in lines]
            + [0.0]
        )
        width = min(max_w, max(210.0, content_w + pad * 2.0 + 10.0))
        button_h = 34.0
        buttons_h = button_h + 12.0 if bubble.buttons else 0.0
        height = pad + 22.0 + len(lines) * line_h + buttons_h + pad - 4.0
        bx = scene.pet_x - width / 2.0
        by = scene.pet_y - self._pet_h - 54.0 - height
        margin = 14.0
        bx = min(max(bx, scene.view.x + margin), scene.view.x + scene.view.w - width - margin)
        by = max(by, scene.view.y + 86.0)
        x0, y0 = bx - ox, by - oy
        x1, y1 = x0 + width, y0 + height
        draw.rounded_rectangle((x0 + 5, y0 + 7, x1 + 5, y1 + 7), radius=16, fill=(15, 23, 42, 46))
        draw.rounded_rectangle(
            (x0, y0, x1, y1), radius=16, fill=style["bg"], outline=style["border"], width=2
        )
        # 指向桌宠的小尾巴（只有气泡在桌宠头顶时画）
        tail_cx = min(max(scene.pet_x - ox, x0 + 22), x1 - 22)
        if scene.pet_y - self._pet_h - 40.0 > y1:
            draw.polygon(
                [(tail_cx - 9, y1 - 1), (tail_cx + 9, y1 - 1), (tail_cx, y1 + 11)],
                fill=style["bg"],
            )
        accent_w = 5.0 if bubble.kind in {"result", "error"} else 0.0
        if accent_w:
            stripe = style["title"]
            draw.rounded_rectangle(
                (x0 + 1, y0 + 12, x0 + 1 + accent_w, y1 - 12), radius=3, fill=stripe
            )
        title_x = x0 + pad + accent_w
        draw.text((title_x, y0 + pad - 6), bubble.title, font=title_font, fill=style["title"])
        cursor_y = y0 + pad + 20.0
        text_color = (30, 41, 59, 255) if bubble.kind != "error" else (127, 29, 29, 255)
        for index, line in enumerate(lines):
            color = (
                _SLATE if (bubble.kind == "question" and index == len(lines) - 1) else text_color
            )
            draw.text((title_x, cursor_y + index * line_h), line, font=text_font, fill=color)
        # 气泡底板在下层、按钮在上层：`Scene.hit` 反向扫描，后追加的优先命中。
        regions: list[Region] = [Region("bubble", bx, by, width, height, {})]
        if bubble.buttons:
            cursor_x = x0 + pad
            btn_y = y1 - pad - button_h + 4.0
            for button in bubble.buttons:
                label_w = btn_font.getlength(button.label)
                btn_w = max(64.0, label_w + 30.0)
                if cursor_x + btn_w > x1 - pad + 1:
                    break
                style_fn = _button_style(button.action)
                fill, outline, fg = style_fn
                draw.rounded_rectangle(
                    (cursor_x, btn_y, cursor_x + btn_w, btn_y + button_h),
                    radius=10,
                    fill=fill,
                    outline=outline,
                    width=2,
                )
                draw.text(
                    (cursor_x + (btn_w - label_w) / 2.0, btn_y + 6.0),
                    button.label,
                    font=btn_font,
                    fill=fg,
                )
                payload = {"action": button.action, **button.payload}
                regions.append(
                    Region(
                        "button",
                        cursor_x + ox,
                        btn_y + oy,
                        btn_w,
                        button_h,
                        payload,
                    )
                )
                cursor_x += btn_w + 10.0
        return regions

    def _draw_menu(
        self, draw: ImageDraw.ImageDraw, scene: Scene, ox: float, oy: float
    ) -> list[Region]:
        menu = scene.menu
        if menu is None:
            return []
        item_h = 34.0
        font = self._font(14, False)
        label_w = max(font.getlength(item.label) for item in menu.items)
        width = max(160.0, label_w + 40.0)
        height = item_h * len(menu.items) + 12.0
        x = min(menu.x, scene.view.x + scene.view.w - width - 8.0)
        y = min(menu.y, scene.view.y + scene.view.h - height - 8.0)
        x = max(x, scene.view.x + 8.0)
        y = max(y, scene.view.y + 8.0)
        x0, y0 = x - ox, y - oy
        draw.rounded_rectangle(
            (x0 + 4, y0 + 6, x0 + width + 4, y0 + height + 6), radius=12, fill=(15, 23, 42, 50)
        )
        draw.rounded_rectangle(
            (x0, y0, x0 + width, y0 + height),
            radius=12,
            fill=(255, 255, 255, 248),
            outline=(203, 213, 225, 255),
            width=2,
        )
        regions: list[Region] = []
        for index, item in enumerate(menu.items):
            item_y = y0 + 6.0 + index * item_h
            if index == menu.hover:
                draw.rounded_rectangle(
                    (x0 + 6, item_y, x0 + width - 6, item_y + item_h - 2),
                    radius=8,
                    fill=(204, 251, 241, 255),
                )
            draw.text((x0 + 16, item_y + 7), item.label, font=font, fill=_INK)
            regions.append(
                Region(
                    "menu",
                    x + 4.0,
                    y + 6.0 + index * item_h,
                    width - 8.0,
                    item_h - 2.0,
                    {"action": item.action, "index": index},
                )
            )
        return regions

    def _draw_progress(self, draw: ImageDraw.ImageDraw, scene: Scene, now: float) -> None:
        anchor = scene.anchor
        ox, oy = scene.view.x, scene.view.y
        w = min(540.0, max(320.0, anchor.w * 0.42))
        h = 54.0
        x = anchor.x - ox + (anchor.w - w) / 2.0
        y = anchor.y - oy + 18.0
        draw.rounded_rectangle(
            (x + 4, y + 6, x + w + 4, y + h + 6), radius=18, fill=(15, 23, 42, 60)
        )
        draw.rounded_rectangle(
            (x, y, x + w, y + h),
            radius=18,
            fill=(15, 23, 42, 236),
            outline=(45, 212, 191, 96),
            width=2,
        )
        pulse = 1.6 * (1.0 + math.sin(now * 6.0))
        cx, cy = x + 24.0, y + 19.0
        draw.ellipse(
            (cx - pulse - 2, cy - pulse - 2, cx + pulse + 2, cy + pulse + 2),
            fill=(45, 212, 191, 70),
        )
        draw.ellipse((cx - pulse, cy - pulse, cx + pulse, cy + pulse), fill=_ACCENT_BRIGHT)
        font = self._font(14, True)
        step = max(1, scene.step)
        text = fit_text(
            f"正在执行 · 第 {step} 步 · {scene.tool_label or '思考中'}", font, w - 118.0
        )
        draw.text((x + 42.0, y + 9.0), text, font=font, fill=(241, 245, 249, 255))
        hint_font = self._font(12, False)
        hint = "Esc 叫停"
        draw.text(
            (x + w - hint_font.getlength(hint) - 18.0, y + 11.0),
            hint,
            font=hint_font,
            fill=(148, 163, 184, 255),
        )
        track_x = x + 22.0
        track_w = w - 44.0
        track_y = y + 38.0
        draw.rounded_rectangle(
            (track_x, track_y, track_x + track_w, track_y + 4.0),
            radius=2,
            fill=(51, 65, 85, 255),
        )
        seg_w = max(60.0, track_w * 0.2)
        pos = (now * 0.55) % 1.0
        seg_x = track_x + pos * (track_w - seg_w)
        draw.rounded_rectangle(
            (seg_x, track_y, seg_x + seg_w, track_y + 4.0),
            radius=2,
            fill=_ACCENT_BRIGHT,
        )


def _button_style(
    action: str,
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int], tuple[int, int, int, int]]:
    if action == "approve":
        return (_ACCENT, _ACCENT, _WHITE)
    if action == "deny":
        return ((255, 255, 255, 255), _RED, _RED)
    if action == "answer_option":
        return ((224, 242, 254, 255), _CYAN, (3, 105, 161, 255))
    return ((241, 245, 249, 255), (148, 163, 184, 255), _SLATE)
