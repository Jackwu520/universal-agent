"""目标（goal）的数据契约与状态机。

**它和 todo 不是一回事，别合并。** todo 回答"这件事分几步、现在第几步"；goal 回答
"这件事怎样算做完、现在还算不算在做"。前者每几步就重写一次，后者可能几十轮不变。
把它们合成一个东西，结果是：改一步计划就得重发一遍目标，而目标一改，历史里的
"用户当初到底要什么"就没了。

设计取自 DSH `packages/goal` 的三条硬约束（自动续跑轮由
`agent/runtime/task/driver.py` + `platform/bootstrap/persistent.py` 承载，本文件只管状态机）：

1. **一个会话最多一个当前目标。** 未完成的（active / paused / blocked）必须先
   edit / pause / complete / block / clear，才能建新的。允许多个目标并存的结果是
   模型同时朝两个方向使劲，而两边都只做一半——日志里看不出任何异常。
2. **变更是带修订号的事件（CAS）。** 调用方必须带上一次读到的 `revision`，
   不匹配就报 `GOAL_STALE` 而不是覆盖。这是为了防住"模型拿着三轮前的视图改目标"：
   它以为自己改了目标，实际改的是已经被用户换掉的那个。
3. **状态机只管相位，不管调度。** `active / paused / blocked / complete` 是事实；
   "要不要自动接着干"是另一个决定（DSH 放在 `goal-round-driver`），在装配层由
   后台任务驱动实现，本文件不 import 任何调度代码。

为什么放在 kernel：tools（参数与回显）、session（事件载荷）、product（接口与前端）
三边都要用，放任何一侧都会逼出反向依赖——和 `todo.py` 同一个理由。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from universal_agent.agent.kernel.exceptions.errors import AgentError, ErrorCode

# 自动续跑的轮数上限。老日志里没有这个键，读出来就是默认值；
# 后台驱动按 `rounds_started / max_rounds` 做轮次预算。
DEFAULT_MAX_ROUNDS = 256

_OBJECTIVE_MAX = 2_000
_BLOCKER_MAX = 500


class GoalPhase(StrEnum):
    """相位。四个值对应四种**不同的下一步**，不是"错误分类"。"""

    ACTIVE = "active"
    PAUSED = "paused"
    BLOCKED = "blocked"
    COMPLETE = "complete"


class GoalAction(StrEnum):
    CREATE = "create"
    EDIT = "edit"
    PAUSE = "pause"
    RESUME = "resume"
    COMPLETE = "complete"
    BLOCK = "block"
    CLEAR = "clear"


class VerificationState(StrEnum):
    """完成声明的核验状态。

    `update_goal(action="complete")` 只产生一个**完成声明**，不是已经验证的事实。
    核验由可信的执行证据（与可选的实际产物检查）在独立于模型的地方完成：
    - `DECLARED`：模型已声明完成，尚未核验（待核实）；
    - `VERIFIED`：核验通过；
    - `UNVERIFIED`：核验未通过或无法确定性核验（必须保留原因，等待人工确认或补充证据）。
    """

    DECLARED = "declared"
    VERIFIED = "verified"
    UNVERIFIED = "unverified"


class GoalVerification(BaseModel):
    """一次核验的快照：状态 + 原因 + 证据摘要。"""

    state: VerificationState = VerificationState.DECLARED
    reason: str = Field(default="", max_length=500)
    checked_at: str = ""
    evidence: list[str] = Field(default_factory=list, max_length=20)


class Goal(BaseModel):
    """当前目标的全量快照。

    全量而不是增量，理由与 `TodoItem` 相同：日志里每一版都自洽，重放不需要回放 diff。
    `created_at / updated_at` 是 ISO 字符串而不是 datetime：它们要进 JSON 事件，
    字符串在日志里肉眼可读，也不会因为时区解析在两端给出不同的值。
    """

    id: str = Field(min_length=1, max_length=64)
    objective: str = Field(min_length=1, max_length=_OBJECTIVE_MAX)
    phase: GoalPhase = GoalPhase.ACTIVE
    revision: int = Field(default=1, ge=1)
    rounds_started: int = Field(default=0, ge=0)
    max_rounds: int = Field(default=DEFAULT_MAX_ROUNDS, ge=1)
    blocker: str | None = Field(default=None, max_length=_BLOCKER_MAX)
    # 完成声明的核验状态。旧日志没有该字段 → None，按"未核验"处理（不能当成已验证）。
    verification: GoalVerification | None = None
    created_at: str = ""
    updated_at: str = ""

    @property
    def finished(self) -> bool:
        return self.phase is GoalPhase.COMPLETE


class GoalError(AgentError):
    code = ErrorCode.GOAL_INVALID


class GoalStaleError(GoalError):
    """修订号不匹配：调用方手里的视图已经过期。"""

    code = ErrorCode.GOAL_STALE


@runtime_checkable
class GoalService(Protocol):
    """工具看到的目标服务。

    工具在 `tools` 层，不允许 import `session`（分层约束），所以这里只声明形状；
    实现放在 `session/goal.py`，由装配处塞进 `ToolContext.services`。
    用 Protocol 而不是抽象基类：装配方不需要继承，测试里一个假对象就能顶替。
    """

    def get(self) -> Goal | None: ...

    def apply(
        self,
        action: GoalAction,
        *,
        objective: str | None = None,
        max_rounds: int | None = None,
        blocker: str | None = None,
        revision: int | None = None,
        # turn/step 只用于把变更归属到某个位置，进不了状态机。
        # 放进 Protocol 是因为实现里有——原型漏掉一个关键字，调用方就编不过。
        turn: int | None = None,
        step: int | None = None,
    ) -> Goal | None: ...


def _clip(text: str, limit: int = 40) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _require_revision(current: Goal, revision: int | None) -> None:
    if revision is None:
        raise GoalError(
            "缺少 revision：先用 get_goal 读一次，把返回的 revision 原样带回来。",
            details={"goal_id": current.id, "revision": current.revision},
        )
    if revision != current.revision:
        raise GoalStaleError(
            f"修订号过期（你带的是 {revision}，当前是 {current.revision}）。"
            "重新 get_goal 再改，别拿旧视图覆盖。",
            details={"goal_id": current.id, "revision": current.revision},
        )


def _next(current: Goal, now: str, **changes: object) -> Goal:
    return current.model_copy(
        update={**changes, "revision": current.revision + 1, "updated_at": now}
    )


def transition(
    current: Goal | None,
    action: GoalAction,
    *,
    new_id: str,
    now: str,
    objective: str | None = None,
    max_rounds: int | None = None,
    blocker: str | None = None,
    revision: int | None = None,
) -> Goal | None:
    """纯函数：给定当前状态与动作，算出下一个状态。

    返回 `None` 只有一个含义——**目标被清掉了**（`clear`）。调用方据此决定是写
    "新快照"还是写"墓碑"，不需要再猜一次。
    """
    if action is GoalAction.CREATE:
        text = " ".join((objective or "").split())
        if not text:
            raise GoalError("create 需要 objective（一句话说清做完的标志）。")
        if current is not None and not current.finished:
            raise GoalError(
                f"已有一个未完成的目标（{current.phase}）：{_clip(current.objective)}。"
                '先用 action="edit" 改它，或 action="clear" 结束它，再建新的。'
                "不要同时推进两个目标。",
                details={"goal_id": current.id, "revision": current.revision},
            )
        return Goal(
            id=new_id,
            objective=text,
            phase=GoalPhase.ACTIVE,
            max_rounds=max_rounds or DEFAULT_MAX_ROUNDS,
            created_at=now,
            updated_at=now,
        )

    if current is None:
        raise GoalError(f'当前没有目标，{action} 无从谈起。要立新目标用 action="create"。')
    _require_revision(current, revision)

    if action is GoalAction.CLEAR:
        return None

    if action is GoalAction.EDIT:
        if current.finished:
            raise GoalError("已完成的目标不能再编辑；需要新目标请先 clear 再 create。")
        text = " ".join((objective or "").split())
        if not text and max_rounds is None:
            raise GoalError("edit 至少要改一样：objective 或 max_rounds。")
        changes: dict[str, object] = {}
        if text:
            changes["objective"] = text
        if max_rounds is not None:
            changes["max_rounds"] = max_rounds
        return _next(current, now, **changes)

    if action is GoalAction.PAUSE:
        if current.phase is not GoalPhase.ACTIVE:
            raise GoalError(f"只有 active 的目标能暂停，当前是 {current.phase}。")
        return _next(current, now, phase=GoalPhase.PAUSED)

    if action is GoalAction.RESUME:
        if current.phase not in (GoalPhase.PAUSED, GoalPhase.BLOCKED):
            raise GoalError(f"只有 paused / blocked 的目标能恢复，当前是 {current.phase}。")
        # 恢复时清掉阻塞原因：留着它，下一轮模型会把已经解决的理由再讲一遍。
        return _next(current, now, phase=GoalPhase.ACTIVE, blocker=None)

    if action is GoalAction.COMPLETE:
        if current.finished:
            raise GoalError("这个目标已经完成了，不需要再标一次。")
        # 这里只登记"完成声明"。真正的核验由驱动层依据可信执行证据/实际产物完成并
        # 持久化（`VerificationState.VERIFIED` / `UNVERIFIED`）；模型无法自行把状态
        # 改成已核验。
        return _next(
            current,
            now,
            phase=GoalPhase.COMPLETE,
            blocker=None,
            verification=GoalVerification(
                state=VerificationState.DECLARED,
                reason="模型声明完成，尚未核验",
                checked_at=now,
            ),
        )

    if action is GoalAction.BLOCK:
        reason = " ".join((blocker or "").split())
        if not reason:
            raise GoalError("block 需要 reason：说清卡在什么外部条件上。")
        if current.finished:
            raise GoalError("已完成的目标不能再标记为阻塞。")
        return _next(current, now, phase=GoalPhase.BLOCKED, blocker=reason)

    raise GoalError(f"未知动作：{action}")


__all__ = [
    "DEFAULT_MAX_ROUNDS",
    "Goal",
    "GoalAction",
    "GoalError",
    "GoalPhase",
    "GoalService",
    "GoalStaleError",
    "GoalVerification",
    "VerificationState",
    "transition",
]
