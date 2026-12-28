"""L5 舞台：导演/仲裁层 ↔ `live2d_helper.exe` 的桥，以及 helper 帧 → PIL 图像。

一帧的流水线：

    PetApp 事件 ──signals.py──▶ PetDirector.handle
    每帧 tick(now, face, anchors)
        ├─ PetDirector.patch(now) ──▶ PerformancePatch（状态/脸/挂件/贴纸/动作/视线/口型）
        ├─ 视线换算：锚点相对脸的位置 → 归一化 (-1..1)，指数平滑避免甩头
        ├─ Live2dRig.update(patch, gaze, lip) ──▶ RigFrame（参数加算 + 动作指令）
        ├─ 动作指令变化 → helper.send(motion_gen++, motion, resets, stop_first)
        ├─ 参数加算变化 → helper.send(params=[(index, value)...])
        └─ helper.read_frame() 新帧（直 alpha BGRA）→ 换序成 RGBA 的 PIL 图

没有动作时 helper 持续循环「待机（猫爪）」；`RigFrame.stop_motion` 且没有新动作时，
舞台把 motion 发回 `idle` 而不是留白，保证画面一直有呼吸/摆动。

本模块不碰 Win32 窗口；渲染失败/模型缺失时 `start()` 返回 False，`PetApp` 回退到
旧的静态立绘（`whale-girl.png`）。
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from universal_agent.interfaces.desktop.pet import signals as sig
from universal_agent.interfaces.desktop.pet.director import (
    Gaze,
    PerformancePatch,
    Personality,
    PetDirector,
)
from universal_agent.interfaces.desktop.pet.live2d_catalog import FACES, MOTIONS, PROPS
from universal_agent.interfaces.desktop.pet.live2d_ipc import (
    IpcError,
    Live2dHelper,
)
from universal_agent.interfaces.desktop.pet.rig import Live2dRig, RigFrame
from universal_agent.interfaces.desktop.pet.signals import ManualKind, PetSignal

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注
    from PIL import Image

#: helper 离屏渲染尺寸（桌面覆盖层里桌宠占的像素盒，脚底锚点对齐 `scene.pet_y`）。
PET_W = 420
PET_H = 460
#: 覆盖层合成帧率（helper 仍按 60fps 渲染，皮肤每 1/28s 左右取一次最新帧）。
_STAGE_INTERVAL = 1.0 / 28.0
#: 无动作时的循环待机动作组。
_REST_MOTION = "idle"
#: 视线平滑系数（每帧向目标靠近的比例，60Hz 下约 0.25s 转到位）。
_GAZE_SMOOTH = 0.2
#: 视线换算跨度（像素）：横向 420px、纵向 320px 对应满偏 ±1。
_GAZE_SPAN_X = 420.0
_GAZE_SPAN_Y = 320.0

_ASSETS = Path(__file__).resolve().parents[1] / "assets" / "live2d"
_PARAMS_FILE = _ASSETS / "c_0120" / "params.json"


def load_param_index(path: Path | None = None) -> dict[str, int]:
    """参数名 → 模型参数下标（顺序与 helper `--meta-out` 的 params 数组一致）。"""
    data = json.loads((path or _PARAMS_FILE).read_text(encoding="utf-8"))
    names = data.get("params")
    if not isinstance(names, list):
        raise ValueError(f"{path or _PARAMS_FILE} 缺少 params 列表")
    return {str(name): index for index, name in enumerate(names)}


def bgra_to_image(data: bytes, width: int, height: int) -> Image.Image:
    """helper 帧（直 alpha BGRA）→ RGBA 的 PIL 图像（`raw` 解码器只做通道换序）。"""
    from PIL import Image as PilImage

    return PilImage.frombuffer("RGBA", (width, height), data, "raw", "BGRA", 0, 1)


@dataclass(frozen=True, slots=True)
class GazeAnchors:
    """视线候选落点（绝对屏幕坐标）；缺失的用 `user` 兜底。"""

    mouse: tuple[float, float] | None = None
    target: tuple[float, float] | None = None
    bubble: tuple[float, float] | None = None
    input: tuple[float, float] | None = None
    user: tuple[float, float] | None = None


class Live2dStage:
    """桌宠的 Live2D 舞台。主线程独占；输入信号、时间由 `PetApp` 喂进来。"""

    def __init__(
        self,
        *,
        helper: Live2dHelper | None = None,
        model: Path | None = None,
        personality: Personality = "standard",
        now: float | None = None,
        seed: int | None = None,
        params_file: Path | None = None,
    ) -> None:
        now = time.time() if now is None else now
        self.director = PetDirector(now=now, personality=personality, seed=seed)
        self.rig = Live2dRig()
        self.helper = helper or Live2dHelper(model=model, width=PET_W, height=PET_H, fps=60)
        self.error = ""
        self._index: dict[str, int] = {}
        self._ready = False
        self._motion_gen = 0
        self._written_params: tuple[tuple[int, float], ...] | None = None
        self._last_seq = 0
        self._image: Any = None
        self._gaze = (0.0, 0.0)
        self._last_tick = 0.0
        self._patch: PerformancePatch | None = None
        self._rig_frame: RigFrame | None = None
        self.params_file = params_file

    # —— 只读状态 ——

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def image(self) -> Any:
        """最近一帧（PIL RGBA 直 alpha）；还没收到帧时为 None。"""
        return self._image

    @property
    def patch(self) -> PerformancePatch | None:
        return self._patch

    @property
    def rig_frame(self) -> RigFrame | None:
        return self._rig_frame

    @property
    def pet_width(self) -> int:
        return PET_W

    @property
    def pet_height(self) -> int:
        return PET_H

    @property
    def frame_interval(self) -> float:
        return _STAGE_INTERVAL

    # —— 生命周期 ——

    def start(self, timeout: float = 60.0) -> bool:
        """加载参数表 + 拉起 helper；任何一步失败都返回 False，原因在 `error`。

        首次载入约 12s（Cubism 渲染器每次启动现编译着色器），热机更快。
        """
        if self._ready:
            return True
        try:
            import PIL  # noqa: F401  # 帧转换需要 Pillow
        except Exception as exc:  # pragma: no cover - 环境缺依赖
            self.error = f"缺少 Pillow：{exc}"
            return False
        try:
            self._index = load_param_index(self.params_file)
        except Exception as exc:
            self.error = f"参数表读取失败：{exc}"
            return False
        if not self.helper.start(timeout=timeout):
            self.error = self.helper.error or "live2d_helper 启动失败"
            return False
        self._ready = True
        # 开机先播循环待机（猫爪），画面才是活的。
        self._issue_motion(_REST_MOTION, resets=())
        return True

    def stop(self) -> None:
        self._ready = False
        self.helper.stop()

    # —— 信号入口（全部转发给导演） ——

    def feed(self, signal: PetSignal) -> None:
        if self._ready:
            self.director.handle(signal)

    def on_agent_event(self, name: str, data: Any, now: float) -> None:
        for signal in sig.from_agent_event(name, data, now):
            self.feed(signal)

    def on_trajectory(self, data: Any, now: float) -> None:
        if isinstance(data, dict):
            for signal in sig.from_trajectory(data, now):
                self.feed(signal)

    def on_approvals(self, items: Any, now: float) -> None:
        for signal in sig.from_approvals(items, now):
            self.feed(signal)

    def on_questions(self, items: Any, now: float) -> None:
        for signal in sig.from_questions(items, now):
            self.feed(signal)

    def on_error(self, now: float) -> None:
        self.feed(PetSignal("task.failed", now, {"reason": "error"}))

    def on_submit(self, now: float) -> None:
        self.feed(sig.submitted(now))

    def on_approval_decided(self, approved: bool, now: float) -> None:
        self.feed(sig.approval_decided(approved, now))

    def on_question_answered(self, now: float) -> None:
        self.feed(sig.question_answered(now))

    def on_escape(self, now: float) -> None:
        self.feed(sig.escape_pressed(now))

    def on_poke(self, now: float, *, drag: bool = False) -> None:
        self.feed(sig.poke(now, drag=drag))

    def on_activity(self, now: float) -> None:
        self.feed(sig.activity(now))

    def perform(self, kind: ManualKind, name: str, now: float) -> bool:
        """右键菜单手动表演；不在目录里的名字返回 False。"""
        if not self._ready:
            return False
        if kind == "face" and name not in FACES:
            return False
        if kind == "prop" and name not in PROPS:
            return False
        if kind == "motion" and name not in MOTIONS:
            return False
        return self.director.perform(kind, name, now)

    # —— 每帧推进 ——

    def tick(self, now: float, *, face: tuple[float, float], anchors: GazeAnchors) -> None:
        """推进一步：导演出补丁 → 仲裁出指令 → 发 helper → 取最新帧。"""
        if not self._ready:
            return
        self._last_tick = now
        patch = self.director.patch(now)
        self._patch = patch
        target = self._gaze_target(patch.gaze, anchors)
        gaze: tuple[float, float] | None = None
        if target is not None and face is not None:
            tx = max(-1.0, min(1.0, (target[0] - face[0]) / _GAZE_SPAN_X))
            ty = max(-1.0, min(1.0, -(target[1] - face[1]) / _GAZE_SPAN_Y))
            sx, sy = self._gaze
            self._gaze = (
                sx + (tx - sx) * _GAZE_SMOOTH,
                sy + (ty - sy) * _GAZE_SMOOTH,
            )
            gaze = self._gaze
        lip = 0.45 + 0.3 * math.sin(now * 11.0) if patch.lip else 0.0
        frame = self.rig.update(patch, gaze=gaze, lip=lip)
        self._rig_frame = frame
        self._apply(frame)
        latest = self.helper.read_frame(last_seq=self._last_seq)
        if latest is not None:
            self._last_seq = latest.seq
            try:
                self._image = bgra_to_image(latest.data, latest.width, latest.height)
            except Exception as exc:  # pragma: no cover - 转换失败不拖垮主循环
                self.error = f"帧转换失败：{exc}"

    # —— 内部 ——

    @staticmethod
    def _gaze_target(which: Gaze, anchors: GazeAnchors) -> tuple[float, float] | None:
        if which == "none":
            return None
        table: dict[str, tuple[float, float] | None] = {
            "mouse": anchors.mouse,
            "target": anchors.target,
            "bubble": anchors.bubble,
            "input": anchors.input,
            "user": anchors.user,
        }
        point = table.get(which)
        if point is None:
            point = anchors.user if which != "user" else None
        return point

    def _issue_motion(self, motion: str, *, resets: tuple[int, ...]) -> None:
        self._motion_gen += 1
        try:
            self.helper.send(
                motion_gen=self._motion_gen,
                motion=motion,
                resets=resets,
                stop_first=True,
            )
        except IpcError as exc:
            self.error = f"控制通道写入失败：{exc}"

    def _apply(self, frame: RigFrame) -> None:
        if frame.start_motion is not None or frame.stop_motion:
            indices = tuple(
                sorted({self._index[name] for name in frame.reset if name in self._index})
            )
            self._issue_motion(frame.start_motion or _REST_MOTION, resets=indices)
        entries: list[tuple[int, float]] = []
        for name, value in frame.params.items():
            index = self._index.get(name)
            if index is None:
                continue
            entries.append((index, round(float(value), 3)))
        entries.sort()
        key = tuple(entries)
        if key != self._written_params:
            self._written_params = key
            try:
                self.helper.send(params=key)
            except IpcError as exc:
                self.error = f"控制通道写入失败：{exc}"
