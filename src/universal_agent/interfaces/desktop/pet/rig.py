"""L4 Live2dRig：把 `PerformancePatch` 裁决成每帧的参数写入与动作指令。

模型的 44 个「表情」全是 Add 混合的参数开关（不是 exp3 表情槽），直接叠加会互相打架，
所以每帧按固定优先级逐层写入，**同一个参数只允许最高层写**：

    动作层(一次性动作独占它写到的参数) > 贴纸层 > 情绪脸层 > 挂件层 > 口型/视线

动作的曲线由渲染后端（Cubism）自己按时间插值，Python 侧只知道「这个动作会写到哪些
参数」（`live2d_catalog.MOTIONS[*].params`）。因此：

- 动作播放期间，它写到的参数视为已被占用：低层同参数不写；`solos` 动作（与情绪脸参数
  有重叠的 `aidale`/`selfie`/`ketchup`）干脆让情绪脸/贴纸/挂件整层让位；
- 动作结束（或切换）时输出 `stop_motion=True` + `reset`：渲染端必须
  `stopAllMotions()`、把这些参数设回默认值再 `saveParameters()`，否则道具/表情会永远
  挂在桌上（原集成踩过的坑）；
- 口型只在 `ParamMouthOpenY` 没被高层占用时叠加；视线只在角度/眼球参数空着时写。

本模块不碰像素与线程：输入补丁 + 当前时间，输出 `RigFrame`，方便单测。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from universal_agent.interfaces.desktop.pet.director import PerformancePatch
from universal_agent.interfaces.desktop.pet.live2d_catalog import (
    EXPRESSIONS,
    MOTIONS,
    PARAM_IDS,
)

#: 视线换算：归一化 [-1, 1] → 头部角度 / 身体角度 / 眼球偏移。
_GAZE_ANGLE_X = 26.0
_GAZE_ANGLE_Y = 22.0
_GAZE_BODY_X = 9.0
_GAZE_BODY_Y = 7.0
_GAZE_EYE = 0.9

_MOUTH_OPEN = "ParamMouthOpenY"


@dataclass(slots=True)
class RigFrame:
    """一帧的渲染指令。`params` 是加算写入，其它字段是给后端的事件。"""

    #: 加算写入的参数（`addParameterValueById` 语义）。
    params: dict[str, float] = field(default_factory=dict)
    #: 需要先 `stopAllMotions()`（换动作或动作结束）。
    stop_motion: bool = False
    #: 要开始的一次性动作组名（与 `stop_motion`/`reset` 同帧时按「先停后播」执行）。
    start_motion: str | None = None
    #: 需要复位到模型默认值的参数（配合 `stop_motion`，复位后 `saveParameters()`）。
    reset: tuple[str, ...] = ()
    #: 当前生效的表演层（调试/测试/渲染层可选使用：如按脸决定是否眨眼）。
    face: str | None = None
    props: tuple[str, ...] = ()
    sticker: str | None = None
    motion: str | None = None


class Live2dRig:
    """参数独占仲裁 + 动作起停/复位。一次性动作由「动作令牌」驱动，令牌变了才动作。"""

    def __init__(self) -> None:
        self._motion: str | None = None
        self._motion_token = 0
        self._motion_claim: frozenset[str] = frozenset()

    @property
    def active_motion(self) -> str | None:
        return self._motion

    def update(
        self,
        patch: PerformancePatch,
        *,
        gaze: tuple[float, float] | None = None,
        lip: float = 0.0,
    ) -> RigFrame:
        """出一个 `RigFrame`。`gaze` 是归一化落点（-1..1，右上为正），`lip` 是开合幅度。"""
        frame = RigFrame(
            face=patch.face,
            props=patch.props,
            sticker=patch.sticker,
            motion=patch.motion,
        )
        claimed: set[str] = set()

        # —— ① 动作层 ——
        active = patch.motion if patch.motion in MOTIONS else None
        if active is not None and (
            active != self._motion or patch.motion_token != self._motion_token
        ):
            if self._motion is not None:
                frame.stop_motion = True
                frame.reset = tuple(sorted(self._motion_claim & PARAM_IDS))
            self._motion = active
            self._motion_token = patch.motion_token
            self._motion_claim = MOTIONS[active].params
            frame.start_motion = active
        elif active is None and self._motion is not None:
            frame.stop_motion = True
            frame.reset = tuple(sorted(self._motion_claim & PARAM_IDS))
            self._motion = None
            self._motion_claim = frozenset()
        claimed.update(self._motion_claim)
        claimed.update(frame.reset)
        frame.motion = self._motion
        solos = self._motion is not None and MOTIONS[self._motion].solos

        # —— ② 贴纸层 ——
        if patch.sticker is not None and not solos:
            self._write_expr(frame, patch.sticker, claimed)
        # —— ③ 情绪脸层 ——
        if patch.face is not None and not solos:
            self._write_expr(frame, patch.face, claimed)
        # —— ④ 状态挂件层 ——
        if not solos:
            for prop in patch.props:
                self._write_expr(frame, prop, claimed)
        # —— ⑤ 口型 / 视线 ——
        if patch.lip and lip > 0.0 and _MOUTH_OPEN not in claimed:
            frame.params[_MOUTH_OPEN] = frame.params.get(_MOUTH_OPEN, 0.0) + lip
        if gaze is not None and patch.gaze != "none":
            self._write_gaze(frame, gaze, claimed)
        return frame

    @staticmethod
    def _write_expr(frame: RigFrame, name: str, claimed: set[str]) -> None:
        rows = EXPRESSIONS.get(name)
        if rows is None:
            return
        for pid, value in rows:
            if pid in claimed:
                continue
            frame.params[pid] = frame.params.get(pid, 0.0) + value
            claimed.add(pid)

    @staticmethod
    def _write_gaze(frame: RigFrame, gaze: tuple[float, float], claimed: set[str]) -> None:
        gx = max(-1.0, min(1.0, gaze[0]))
        gy = max(-1.0, min(1.0, gaze[1]))
        writes = (
            ("ParamAngleX", gx * _GAZE_ANGLE_X),
            ("ParamAngleY", gy * _GAZE_ANGLE_Y),
            ("ParamBodyAngleX", gx * _GAZE_BODY_X),
            ("ParamBodyAngleY", gy * _GAZE_BODY_Y),
            ("ParamEyeBallX", gx * _GAZE_EYE),
            ("ParamEyeBallY", gy * _GAZE_EYE),
        )
        for pid, value in writes:
            if pid in claimed:
                continue
            frame.params[pid] = frame.params.get(pid, 0.0) + value
            claimed.add(pid)
