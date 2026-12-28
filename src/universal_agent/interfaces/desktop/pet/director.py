"""L2/L3 桌面 Live2D 导演：把归一后的信号折叠成「此刻该演什么」。

- L2 意图状态机：13 个状态（待命/听取/思考/查资料/桌面操作/打字/等审批/等回答/完成/
  失败/被叫停/打盹/被戳），决定此刻的心情与视线；
- L3 表演编排：把状态翻译成 `PerformancePatch`（情绪脸 + 挂件 + 贴纸 + 动作 + 视线 +
  口型），自带优先级 / 最短保持 / 冷却 / 递进规则，不懂任何参数 id。

这里不碰像素、不碰 Win32、不碰时钟（`now` 全由调用方传入），所以能用假时钟把每个
状态、每次冷却、每档性格都跑进单测。参数仲裁与复位在 `rig.py`，渲染在渲染后端。
每条节奏规则都对应方案页 `live2d-pet-binding.html` 里写死的那张表：

- 「干活中间只动眼睛和嘴，节点才变脸」：工作态（思考/查资料/桌面操作/打字）不设
  情绪脸，只换视线与口型；只有开始、完成、失败、被叫停、等审批、等回答、被戳才换脸；
- 动作间隔 ≥ 5s，贴纸同款 3s 内不重复，同一张脸最短保持 0.8s；
- 失败递进：流汗 →（阴暗+晕晕）→（哭 / 吐魂），不重复演同一张；
- 三档性格：安静只变脸+视线+口型；标准加动作与贴纸；活泼待机池更大更勤。
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Literal

from universal_agent.interfaces.desktop.pet.live2d_catalog import (
    EXPRESSIONS,
    FACES,
    MOTIONS,
    PROPS,
)
from universal_agent.interfaces.desktop.pet.signals import ManualKind, PetSignal

State = Literal[
    "idle",
    "listen",
    "think",
    "research",
    "desktop",
    "typing",
    "approval",
    "question",
    "done",
    "failed",
    "cancelled",
    "doze",
    "poke",
]
Gaze = Literal["mouse", "target", "bubble", "input", "user", "none"]
Personality = Literal["quiet", "standard", "lively"]

#: 空闲多久打盹（闭眼口水）。
DOZE_AFTER = 75.0
#: 同一张脸最短保持（秒）：期间只能被更高优先级的脸顶掉。
MIN_FACE_HOLD = 0.8
#: 两次一次性动作之间的最小间隔（秒）。
MOTION_GAP = 5.0
#: 同一张贴纸的冷却（秒）。
STICKER_COOLDOWN = 3.0
#: 状态挂件最多同时几个。
MAX_PROPS = 2
#: 思考超过多久还没出工具 → 晕晕。
THINK_STUCK_AFTER = 12.0
#: 等审批超过多久卖萌一次（待机猫爪）。
APPROVAL_BORED_AFTER = 15.0
#: 右键手动表演占场多久后交回自动导演。
MANUAL_HOLD = 20.0

#: 瞬态状态的保持时长（秒）；到点回到「底层状态」。
_HOLD: dict[str, float] = {
    "listen": 1.2,
    "done": 2.4,
    "failed": 2.6,
    "cancelled": 1.6,
    "poke": 1.2,
}

#: 工作态：这些状态之间切换不换脸，只换视线/口型/挂件。
_WORK_STATES: frozenset[str] = frozenset({"think", "research", "desktop", "typing"})

#: 状态自带的「长驻脸」：只要状态还在就保持（`ttl=None`）。
_PERSISTENT_FACE: dict[str, str] = {
    "approval": "调皮",
    "question": "呆呆眼",
    "doze": "闭眼口水",
}

#: 状态自带的「粘性挂件」。
_STATE_PROPS: dict[str, tuple[str, ...]] = {
    "research": ("圆眼镜",),
    "approval": ("感叹号",),
    "question": ("问号",),
}

#: 状态的视线落点（由渲染层/装配层换算成归一化坐标）。
_STATE_GAZE: dict[str, Gaze] = {
    "idle": "mouse",
    "listen": "input",
    "think": "target",
    "research": "target",
    "desktop": "target",
    "typing": "target",
    "approval": "bubble",
    "question": "user",
    "done": "user",
    "failed": "bubble",
    "cancelled": "user",
    "doze": "none",
    "poke": "user",
}

#: 换脸优先级：状态长驻脸 1 < 事件脸 2 < 高光/崩溃脸 3。
_FACE_PRIORITY: dict[str, int] = {
    "调皮": 1,
    "呆呆眼": 1,
    "闭眼口水": 1,
    "星星眼": 2,
    "脸红": 2,
    "爱心眼": 2,
    "晕晕": 2,
    "悲伤": 2,
    "吐舌": 2,
    "开心兴奋": 3,
    "生气": 3,
    "哭": 3,
    "吐魂": 3,
}

#: 待机随机池：动作（按性格档）+ 贴纸。
_IDLE_MOTIONS: dict[str, tuple[str, ...]] = {
    "quiet": (),
    "standard": ("selfieQuick",),
    "lively": ("selfieQuick", "ketchup", "selfie", "splash"),
}
_IDLE_STICKERS: dict[str, tuple[str, ...]] = {
    "quiet": (),
    "standard": ("情绪花花", "love"),
    "lively": ("情绪花花", "love", "心跳", "挤"),
}
_IDLE_GAP: dict[str, tuple[float, float]] = {
    "quiet": (1.0e9, 1.0e9),
    "standard": (10.0, 25.0),
    "lively": (7.0, 16.0),
}


def _as_manual_kind(value: object) -> ManualKind | None:
    if value == "face":
        return "face"
    if value == "prop":
        return "prop"
    if value == "motion":
        return "motion"
    return None


@dataclass(frozen=True, slots=True)
class PerformancePatch:
    """导演给参数仲裁层的「这一帧该演什么」。动作与脸部只用模型里的名字。"""

    state: State
    face: str | None = None
    props: tuple[str, ...] = ()
    sticker: str | None = None
    motion: str | None = None
    #: 每次开始新动作自增；同一动作连演两次也能被仲裁层区分出来。
    motion_token: int = 0
    gaze: Gaze = "mouse"
    lip: bool = False


class PetDirector:
    """桌宠导演：`handle(signal)` 喂事件，`tick(now)` 推进时间，`patch(now)` 取结果。"""

    def __init__(
        self,
        *,
        now: float = 0.0,
        personality: Personality = "standard",
        seed: int | None = None,
    ) -> None:
        self._rng = random.Random(seed)
        self._personality: Personality = personality
        self._now = now
        self._last_activity = now
        self._state: State = "idle"
        self._state_since = now
        self._transient_until: float | None = None
        self._base: State = "think"
        self._task_active = False
        self._approval = False
        self._question = False
        self._fail_count = 0
        self._face: str | None = None
        self._face_since = 0.0
        self._face_until: float | None = None
        self._face_priority = 0
        self._sticker: str | None = None
        self._sticker_until = 0.0
        self._sticker_at: dict[str, float] = {}
        self._motion: str | None = None
        self._motion_until = 0.0
        self._motion_token = 0
        self._last_motion_at = now - MOTION_GAP
        self._bored_done = False
        self._next_idle_at = now + self._idle_gap()
        self._manual_kind: ManualKind | None = None
        self._manual_name = ""
        self._manual_until = 0.0

    # —— 只读状态（调试 / 单测 / 覆盖层用） ——

    @property
    def state(self) -> State:
        return self._state

    @property
    def personality(self) -> Personality:
        return self._personality

    @property
    def task_active(self) -> bool:
        return self._task_active

    @property
    def fail_count(self) -> int:
        return self._fail_count

    # —— 主入口 ——

    def handle(self, signal: PetSignal) -> None:
        """喂一条信号并立即生效（时间不倒退：`signal.now` 早于内部时钟按当前时钟算）。"""
        now = max(signal.now, self._now)
        self._now = now
        self._last_activity = now
        kind = signal.kind
        if kind == "activity":
            return
        if self._state == "doze":
            self._enter(self._rest_state(), now)
        if kind == "task.submit":
            self._on_submit(now)
        elif kind == "agent.step":
            self._work("think", now)
        elif kind == "agent.tool":
            self._work(self._tool_work_state(signal.payload), now)
        elif kind == "trajectory":
            self._on_trajectory(signal.payload, now)
        elif kind == "approval.pending":
            if self._task_active:
                self._approval = True
                self._enter("approval", now)
        elif kind == "approval.cleared":
            self._on_approval_cleared(signal.payload, now)
        elif kind == "question.pending":
            if self._task_active:
                self._question = True
                self._enter("question", now)
        elif kind == "question.cleared":
            self._on_question_cleared(signal.payload, now)
        elif kind == "task.done":
            self._on_done(now)
        elif kind == "task.failed":
            self._on_failed(signal.payload, now)
        elif kind == "task.cancelled":
            self._on_cancelled(signal.payload, now)
        elif kind in {"interaction.poke", "interaction.drag"}:
            self._on_poke(now, drag=kind == "interaction.drag")
        elif kind == "menu.perform":
            self._on_menu(signal.payload, now)
        elif kind == "agent.notice":
            return

    def tick(self, now: float) -> None:
        """推进时间：瞬态回落、脸/贴纸/动作过期、打盹、卡住、等审批卖萌、待机池。"""
        now = max(now, self._now)
        self._now = now
        if self._manual_kind is not None and now >= self._manual_until:
            self._manual_kind = None
        if self._transient_until is not None and now >= self._transient_until:
            self._enter(self._rest_state(), now)
        if self._face is not None and self._face_until is not None and now >= self._face_until:
            self._face = None
            self._face_until = None
            self._face_priority = 0
        if self._sticker is not None and now >= self._sticker_until:
            self._sticker = None
        if self._motion is not None and now >= self._motion_until:
            self._motion = None
        if self._state == "idle" and now - self._last_activity >= DOZE_AFTER:
            self._enter("doze", now)
            return
        persistent = _PERSISTENT_FACE.get(self._state)
        if (
            persistent is not None
            and self._face is None
            and self._manual_kind is None
            and self._transient_until is None
        ):
            self._apply_face(persistent, now, ttl=None, priority=_FACE_PRIORITY[persistent])
        if self._state == "think" and now - self._state_since >= THINK_STUCK_AFTER:
            self._apply_face("晕晕", now, ttl=2.5, priority=_FACE_PRIORITY["晕晕"])
        if (
            self._state == "approval"
            and not self._bored_done
            and now - self._state_since >= APPROVAL_BORED_AFTER
        ):
            self._bored_done = True
            self._maybe_motion("idle", now)
        self._idle_pool(now)

    def patch(self, now: float) -> PerformancePatch:
        """当前这一帧的表演补丁（内部先 `tick(now)`，幂等）。"""
        self.tick(now)
        face = self._face
        props = _STATE_PROPS.get(self._state, ())
        sticker = self._sticker if self._sticker is not None and now < self._sticker_until else None
        motion = self._motion if self._motion is not None and now < self._motion_until else None
        if self._manual_kind is not None and now < self._manual_until:
            if self._manual_kind == "face":
                face = self._manual_name
                props = ()
                sticker = None
            elif self._manual_kind == "prop":
                props = (self._manual_name,)
                sticker = None
            else:
                face = None
                props = ()
                sticker = None
        return PerformancePatch(
            state=self._state,
            face=face,
            props=props[:MAX_PROPS],
            sticker=sticker,
            motion=motion,
            motion_token=self._motion_token,
            gaze=_STATE_GAZE[self._state],
            lip=self._state == "typing",
        )

    def perform(self, kind: ManualKind, name: str, now: float) -> bool:
        """右键菜单手动表演：占场 `MANUAL_HOLD` 秒，之后自动交回导演。"""
        if kind == "face":
            if name not in FACES:
                return False
        elif kind == "prop":
            if name not in PROPS:
                return False
        elif name not in MOTIONS:
            return False
        self._now = max(now, self._now)
        if kind == "motion":
            self._start_motion(name, self._now)
        self._manual_kind = kind
        self._manual_name = name
        self._manual_until = self._now + MANUAL_HOLD
        return True

    # —— 信号处理 ——

    def _on_submit(self, now: float) -> None:
        self._task_active = True
        self._approval = False
        self._question = False
        self._base = "think"
        # 新任务一律以「星星眼」开场：清掉上一轮遗留的脸（如失败后的晕晕/吐舌）。
        self._clear_face()
        self._enter("listen", now)
        self._apply_face("星星眼", now, ttl=1.2, priority=_FACE_PRIORITY["星星眼"])
        self._maybe_motion("splash", now)

    def _on_trajectory(self, payload: dict[str, object], now: float) -> None:
        if not self._task_active:
            return
        kind = str(payload.get("kind") or "")
        if kind in {"type", "browser_type"}:
            self._work("typing", now)
        elif kind.startswith("browser_"):
            self._work("research", now)
        elif kind in {"focus_window", "open_file", "click", "scroll", "press_key"}:
            self._work("desktop", now)

    def _on_approval_cleared(self, payload: dict[str, object], now: float) -> None:
        self._approval = False
        if self._state == "approval":
            self._enter(self._rest_state(), now)
        approved = payload.get("approved")
        if approved is True:
            self._apply_face("星星眼", now, ttl=1.0, priority=_FACE_PRIORITY["星星眼"])
        elif approved is False:
            self._apply_face("悲伤", now, ttl=2.4, priority=_FACE_PRIORITY["悲伤"])
            self._apply_sticker("流汗", now, ttl=1.5)

    def _on_question_cleared(self, payload: dict[str, object], now: float) -> None:
        self._question = False
        if self._state == "question":
            self._enter(self._rest_state(), now)
        if payload.get("answered") is True:
            self._apply_face("星星眼", now, ttl=1.0, priority=_FACE_PRIORITY["星星眼"])

    def _on_done(self, now: float) -> None:
        self._task_active = False
        self._approval = False
        self._question = False
        self._fail_count = 0
        self._enter("done", now)
        self._apply_face("开心兴奋", now, ttl=2.4, priority=_FACE_PRIORITY["开心兴奋"])
        self._apply_sticker("情绪花花", now, ttl=1.8)
        if self._personality == "standard":
            self._maybe_motion("aidale", now)
        elif self._personality == "lively":
            self._maybe_motion(self._rng.choice(("aidale", "selfie")), now)

    def _on_failed(self, payload: dict[str, object], now: float) -> None:
        self._task_active = False
        self._approval = False
        self._question = False
        self._fail_count += 1
        self._enter("failed", now)
        count = self._fail_count
        exhausted = bool(payload.get("long_task")) or count >= 4
        if count == 1:
            self._apply_face("悲伤", now, ttl=2.4, priority=_FACE_PRIORITY["悲伤"])
            self._apply_sticker("流汗", now, ttl=1.5)
        elif count == 2:
            self._apply_face("晕晕", now, ttl=3.0, priority=_FACE_PRIORITY["晕晕"])
            self._apply_sticker("阴暗", now, ttl=2.2)
        elif exhausted:
            self._apply_face("吐魂", now, ttl=2.8, priority=_FACE_PRIORITY["吐魂"])
            self._apply_sticker("阴暗", now, ttl=2.2)
        else:
            self._apply_face("哭", now, ttl=2.6, priority=_FACE_PRIORITY["哭"])
            self._apply_sticker("阴暗", now, ttl=2.2)

    def _on_cancelled(self, payload: dict[str, object], now: float) -> None:
        self._task_active = False
        self._approval = False
        self._question = False
        self._enter("cancelled", now)
        source = str(payload.get("source") or "cancel")
        if source == "esc":
            self._apply_face("吐舌", now, ttl=1.6, priority=_FACE_PRIORITY["吐舌"])
        elif source == "deny":
            self._apply_face("悲伤", now, ttl=2.4, priority=_FACE_PRIORITY["悲伤"])
        else:
            self._apply_face("悲伤", now, ttl=2.2, priority=_FACE_PRIORITY["悲伤"])
        self._apply_sticker("流汗", now, ttl=1.5)

    def _on_poke(self, now: float, *, drag: bool) -> None:
        self._enter("poke", now)
        face = "脸红" if drag else self._rng.choice(("脸红", "爱心眼"))
        self._apply_face(face, now, ttl=1.2, priority=_FACE_PRIORITY[face])
        self._apply_sticker(self._rng.choice(("心跳", "love")), now, ttl=1.5)

    def _on_menu(self, payload: dict[str, object], now: float) -> None:
        manual = _as_manual_kind(payload.get("kind"))
        if manual is not None:
            self.perform(manual, str(payload.get("name") or ""), now)

    # —— 状态机内部 ——

    def _work(self, work_state: State, now: float) -> None:
        """工作态推进：只在「工作态之间」切换；听取/审批等瞬态不被它打断。"""
        if not self._task_active:
            return
        self._base = work_state
        if self._state in _WORK_STATES:
            self._enter(work_state, now)

    def _rest_state(self) -> State:
        """卸掉瞬态/被戳后该回到哪：审批 > 问答 > 当前工作态 > 待命。"""
        if self._task_active:
            if self._approval:
                return "approval"
            if self._question:
                return "question"
            return self._base
        return "idle"

    def _enter(self, state: State, now: float) -> None:
        if state == self._state and state in _HOLD:
            # 同一瞬态重复进入（如 Esc 后紧接 turn-end）：只续时，不重演。
            self._transient_until = now + _HOLD[state]
            return
        self._state = state
        self._state_since = now
        self._bored_done = False
        self._transient_until = now + _HOLD[state] if state in _HOLD else None
        if self._face is not None and self._face_until is None:
            # 上一张是长驻脸：离开它的状态就摘掉。
            if self._face != _PERSISTENT_FACE.get(state):
                self._face = None
                self._face_priority = 0
        persistent = _PERSISTENT_FACE.get(state)
        if persistent is not None and self._manual_kind is None:
            self._apply_face(persistent, now, ttl=None, priority=_FACE_PRIORITY[persistent])
        if state in _WORK_STATES and state != "think" and self._face == "晕晕":
            # 工具终于出结果了：思考卡住时的「晕晕」立刻摘掉，不带到下一步。
            self._clear_face()
        if state == "idle":
            self._next_idle_at = now + self._idle_gap()

    def _idle_gap(self) -> float:
        lo, hi = _IDLE_GAP[self._personality]
        return self._rng.uniform(lo, hi)

    def _clear_face(self) -> None:
        self._face = None
        self._face_until = None
        self._face_priority = 0

    def _apply_face(
        self, name: str, now: float, *, ttl: float | None = None, priority: int = 1
    ) -> bool:
        if name not in EXPRESSIONS:
            return False
        if self._face == name:
            self._face_until = None if ttl is None else now + ttl
            self._face_priority = max(self._face_priority, priority)
            return True
        if self._face is not None:
            age = now - self._face_since
            if priority < self._face_priority:
                return False
            if age < MIN_FACE_HOLD and priority <= self._face_priority:
                return False
        self._face = name
        self._face_since = now
        self._face_until = None if ttl is None else now + ttl
        self._face_priority = priority
        return True

    def _apply_sticker(self, name: str, now: float, *, ttl: float) -> bool:
        if self._personality == "quiet" or name not in PROPS:
            return False
        if now - self._sticker_at.get(name, -1.0e9) < STICKER_COOLDOWN:
            return False
        self._sticker = name
        self._sticker_until = now + ttl
        self._sticker_at[name] = now
        return True

    def _start_motion(self, name: str, now: float) -> None:
        self._motion = name
        self._motion_until = now + MOTIONS[name].duration + 0.15
        self._motion_token += 1
        self._last_motion_at = now

    def _maybe_motion(self, name: str, now: float) -> bool:
        if self._personality == "quiet" or name not in MOTIONS:
            return False
        if now - self._last_motion_at < MOTION_GAP:
            return False
        self._start_motion(name, now)
        return True

    def _idle_pool(self, now: float) -> None:
        if self._state != "idle" or self._manual_kind is not None:
            return
        if self._personality == "quiet" or now < self._next_idle_at:
            return
        lo, hi = _IDLE_GAP[self._personality]
        self._next_idle_at = now + self._rng.uniform(lo, hi)
        motions = _IDLE_MOTIONS[self._personality]
        stickers = _IDLE_STICKERS[self._personality]
        if motions and (not stickers or self._rng.random() < 0.55):
            self._maybe_motion(self._rng.choice(motions), now)
        elif stickers:
            self._apply_sticker(self._rng.choice(stickers), now, ttl=1.8)

    @staticmethod
    def _tool_work_state(payload: dict[str, object]) -> State:
        name = str(payload.get("name") or "")
        args = payload.get("arguments")
        arg_map = args if isinstance(args, dict) else {}
        if name == "app_control":
            return "typing" if arg_map.get("action") == "type_text" else "desktop"
        if name == "windows_control_mode":
            return "desktop"
        if name == "browser_type":
            return "typing"
        if name.startswith("browser_"):
            return "research"
        return "think"
