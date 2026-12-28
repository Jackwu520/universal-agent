"""L1 信号归一：会话事件、真实操作轨迹、审批/问答、鼠标互动 → `PetSignal`。

导演层（`director.py`）只认这一种输入，不认识 HTTP、SSE、Win32 或鼠标回调。
所有归一函数都是纯函数（输入字典/列表 + 时间戳，输出信号列表），方便单测；
`now` 一律由调用方传入，不在模块里读系统时钟。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

SignalKind = Literal[
    "task.submit",
    "task.done",
    "task.failed",
    "task.cancelled",
    "agent.step",
    "agent.tool",
    "agent.notice",
    "trajectory",
    "approval.pending",
    "approval.cleared",
    "question.pending",
    "question.cleared",
    "interaction.poke",
    "interaction.drag",
    "activity",
    "menu.perform",
]

ManualKind = Literal["face", "prop", "motion"]


@dataclass(frozen=True, slots=True)
class PetSignal:
    """一条归一后的信号。`payload` 的字段由 `kind` 决定，导演层按需读取。"""

    kind: SignalKind
    now: float
    payload: dict[str, Any] = field(default_factory=dict)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


# ———————————————————————————— 会话事件 ————————————————————————————


def from_agent_event(name: str, data: Any, now: float) -> list[PetSignal]:
    """`/sessions/.../events` 的 SSE 事件 → 信号（与 `scene.handle_agent_event` 同口径）。"""
    payload = _as_dict(data)
    if name in {"agent/turn-start", "agent/step-start"}:
        return [PetSignal("agent.step", now, {"step": payload.get("step")})]
    if name == "agent/tool-start":
        return [
            PetSignal(
                "agent.tool",
                now,
                {"name": str(payload.get("name") or ""), "arguments": payload.get("arguments")},
            )
        ]
    if name == "agent/notice":
        return [PetSignal("agent.notice", now, {"text": str(payload.get("text") or "")})]
    if name != "agent/turn-end":
        return []
    reason = str(payload.get("reason") or "")
    text = str(payload.get("text") or "").strip()
    if reason == "completed":
        return [PetSignal("task.done", now, {"text": text})]
    if reason in {"aborted", "interrupted"} or payload.get("cancel_cause"):
        return [PetSignal("task.cancelled", now, {"source": "cancel", "text": text})]
    if reason == "blocked":
        return [PetSignal("task.failed", now, {"reason": "blocked", "text": text})]
    return [PetSignal("task.failed", now, {"reason": reason or "unknown", "text": text})]


# ———————————————————————————— 真实操作轨迹 ————————————————————————————


def from_trajectory(event: dict[str, Any], now: float) -> list[PetSignal]:
    """`/pet/trajectory` 的一条轨迹事件 → 信号（空 kind 丢弃）。"""
    kind = str(event.get("kind") or "")
    if not kind:
        return []
    return [PetSignal("trajectory", now, {"kind": kind, "payload": _as_dict(event.get("payload"))})]


# ———————————————————————————— 审批与问答 ————————————————————————————


def _rows(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    return [row for row in items if isinstance(row, dict)]


def from_approvals(items: Any, now: float) -> list[PetSignal]:
    """待审批列表：非空 → `approval.pending`；变空 → `approval.cleared`（去向未知）。"""
    rows = _rows(items)
    if not rows:
        return [PetSignal("approval.cleared", now, {"approved": None})]
    first = rows[0]
    return [
        PetSignal(
            "approval.pending",
            now,
            {
                "call_id": str(first.get("tool_call_id") or first.get("approval_id") or ""),
                "tool": str(first.get("tool") or ""),
            },
        )
    ]


def from_questions(items: Any, now: float) -> list[PetSignal]:
    """待回答列表：非空 → `question.pending`；变空 → `question.cleared`。"""
    rows = _rows(items)
    if not rows:
        return [PetSignal("question.cleared", now, {"answered": None})]
    first = rows[0]
    return [
        PetSignal(
            "question.pending",
            now,
            {
                "question_id": str(first.get("question_id") or ""),
                "count": len(first.get("questions") or []),
            },
        )
    ]


# ———————————————————————————— 界面互动 ————————————————————————————


def submitted(now: float) -> PetSignal:
    """输入条提交了新指令。"""
    return PetSignal("task.submit", now)


def approval_decided(approved: bool, now: float) -> PetSignal:
    """用户点了审批气泡的「允许/拒绝」。"""
    return PetSignal("approval.cleared", now, {"approved": approved})


def question_answered(now: float) -> PetSignal:
    """用户提交了回答（点选项或输入条）。"""
    return PetSignal("question.cleared", now, {"answered": True})


def escape_pressed(now: float) -> PetSignal:
    """Esc 叫停：立刻给反馈，不等 turn-end。"""
    return PetSignal("task.cancelled", now, {"source": "esc"})


def poke(now: float, *, drag: bool = False) -> PetSignal:
    """点中桌宠（alpha 区域）或拖动她。"""
    return PetSignal("interaction.drag" if drag else "interaction.poke", now)


def activity(now: float) -> PetSignal:
    """鼠标移动/按键等轻活动：只刷新空闲计时，不改变表演。"""
    return PetSignal("activity", now)


def menu_perform(kind: ManualKind, name: str, now: float) -> PetSignal:
    """右键菜单手动表演一个表情/挂件/动作。"""
    return PetSignal("menu.perform", now, {"kind": kind, "name": name})
