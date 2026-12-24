"""目标的服务层：从事件流折出当前目标，并把变更写回去。

放在 session 而不是 kernel：它必须持有 `SessionLog`（唯一的写入入口）。
kernel 里只有形状（`Goal` / `GoalService` 协议），工具拿到的就是这个协议，
所以工具那边不需要 import 这个文件——分层守门才不会被"顺手 import"打穿。

**目标不随对话一起被压缩。** 它是一条独立事件（`goal/change`），`Compactor` 只折叠
消息事件，碰不到它。这是刻意的：摘要会丢细节，而"用户要什么"恰恰是最不能丢的细节。

**权威入口与模型入口分开**：`author` 默认 `MODEL`（fail-closed），工具调用必须显式
按模型身份落盘；用户/可信入口（API、CLI 清除）显式传 `USER`。权威验收条件的可信入口
只有两类：用户/API 直接设定（`author=USER`），或模型经 R4 审批后由工具 handler 传
`acceptance_approved=True` 补写的 `command_exit_zero`（仅补空，文件类条件仍只允许
用户/API 设定）。历史版本随事件日志保留。
"""

from __future__ import annotations

from collections.abc import Sequence

from universal_agent.kernel.clock import (
    Clock,
    SystemClock,
)
from universal_agent.kernel.goal import (
    AcceptanceCondition,
    Goal,
    GoalAction,
    GoalError,
    GoalOrigin,
    GoalPhase,
    GoalVerification,
    VerificationSource,
    VerificationState,
    amend_goal,
    transition,
)
from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
)
from universal_agent.session.log import SessionLog


def fold_goal(events: Sequence[SessionEvent]) -> Goal | None:
    """当前目标 = 最后一条 `goal/change` 之后的快照；`clear` 让它变成 None。

    取最后一条而不是合并：每次变更都是全量快照，合并反而会把已清除的目标粘回来
    （与 `latest_todos` 同一个理由）。日志损坏（载荷不是对象）时**跳过**而不是抛错：
    一个字段坏了不该让整个会话打不开，而且目标本来就有"没有"这个合法状态。
    """
    current: Goal | None = None
    for event in events:
        if event.type is not SessionEventType.GOAL_CHANGE:
            continue
        # 判据是 `operation`，不是"goal 为空"：clear 的载荷里放的是被清掉的那一个
        # （墓碑），拿它当"当前目标"会让清空永远不生效——而且看起来一切正常。
        if event.data.get("operation") == "clear":
            current = None
            continue
        raw = event.data.get("goal")
        if not isinstance(raw, dict):
            continue
        try:
            current = Goal.model_validate(raw)
        except ValueError:
            continue
    return current


class SessionGoalService:
    """一个会话一个实例，和 `SessionLog` 同寿。

    不是单例：两个会话各自的目标互不相干，共享一个服务会把 A 的目标写进 B 的日志。
    """

    def __init__(self, log: SessionLog, *, clock: Clock | None = None) -> None:
        self._log = log
        self._clock = clock or SystemClock()

    def _now(self) -> str:
        return self._clock.now().isoformat(timespec="seconds")

    def get(self) -> Goal | None:
        return fold_goal(self._log.events)

    def apply(
        self,
        action: GoalAction,
        *,
        objective: str | None = None,
        max_rounds: int | None = None,
        blocker: str | None = None,
        revision: int | None = None,
        acceptance: Sequence[AcceptanceCondition] | None = None,
        acceptance_source: str = "user",
        acceptance_note: str | None = None,
        acceptance_approved: bool = False,
        author: GoalOrigin = GoalOrigin.MODEL,
        turn: int | None = None,
        step: int | None = None,
    ) -> Goal | None:
        """校验 → 落事件 → 返回新状态。校验失败抛 `GoalError`，日志一个字不写。

        `turn`/`step` 缺省时取日志里的当前值：工具调用总在某个 step 里，
        但"取不到"不该让目标改不了——归属信息是给人看的，不是状态机的一部分。

        `author` 默认 `MODEL`：模型默认不能设定/修改权威验收条件、不能改目标原文、
        不能清除用户目标或已完成（含未核验）的目标。可信入口显式传 `GoalOrigin.USER`；
        工具 handler 在 R4 审批通过后传 `acceptance_approved=True`，仅限补写
        `command_exit_zero`（模型不可控该参数）。
        """
        current = self.get()
        goal = transition(
            current,
            action,
            new_id=f"g{self._log.next_seq}",
            now=self._now(),
            objective=objective,
            max_rounds=max_rounds,
            blocker=blocker,
            revision=revision,
            acceptance=acceptance,
            acceptance_source=acceptance_source,
            acceptance_note=acceptance_note,
            acceptance_approved=acceptance_approved,
            author=author,
        )
        self._log.goal_change(
            goal if goal is not None else current,
            operation=str(action),
            turn=turn if turn is not None else self._log.last_turn(),
            step=step if step is not None else 0,
        )
        return goal

    def amend_definition(
        self,
        *,
        goal_id: str,
        revision: int,
        objective: str | None = None,
        max_rounds: int | None = None,
        acceptance: Sequence[AcceptanceCondition] | None = None,
        source: str = "user",
        note: str | None = None,
        turn: int | None = None,
        step: int = 0,
    ) -> Goal:
        """用户/可信入口修改目标定义或验收条件（带 CAS，保留历史，作废旧核验）。

        这不是模型工具可达的路径；失败抛 `GoalStaleError` / `GoalError`，日志不写。
        """
        current = self.get()
        if current is None:
            raise GoalError("当前没有目标，无法修改目标定义或验收条件。")
        if current.id != goal_id:
            raise GoalError(
                f"目标 ID 不匹配（请求的是 {goal_id}，当前是 {current.id}）。",
                details={"goal_id": current.id, "revision": current.revision},
            )
        updated = amend_goal(
            current,
            now=self._now(),
            revision=revision,
            objective=objective,
            max_rounds=max_rounds,
            acceptance=acceptance,
            acceptance_source=source,
            acceptance_note=note,
        )
        self._log.goal_change(
            updated,
            operation="amend",
            turn=turn if turn is not None else self._log.last_turn(),
            step=step,
        )
        return updated

    def record_verification(
        self,
        *,
        state: VerificationState,
        reason: str = "",
        evidence: Sequence[str] = (),
        source: VerificationSource = VerificationSource.PROGRAM,
        confirmed_goal_id: str | None = None,
        confirmed_revision: int | None = None,
        turn: int | None = None,
        step: int = 0,
    ) -> Goal | None:
        """把完成声明的核验结论落盘（覆盖式快照，不改变相位）。

        只有刚声明完成（phase=complete）的目标才有核验可言；已经终态一致时幂等，
        不重复追加事件。写入的是 `goal/change` 全量快照，重启后 `fold_goal` 直接
        读回同一个核验状态——不需要另建账本。

        `source` 区分程序自动核验与人工确认；`confirmed_goal_id` / `confirmed_revision`
        记录人工确认审计锚点（被确认的目标 ID 与修订版本）。
        """
        current = self.get()
        if current is None or current.phase is not GoalPhase.COMPLETE:
            return current
        trimmed_reason = reason.strip()[:500]
        evidence_list = [str(item)[:200] for item in list(evidence)[:20]]
        existing = current.verification
        if (
            existing is not None
            and existing.state is state
            and existing.reason == trimmed_reason
            and existing.evidence == evidence_list
            and existing.source is source
            and existing.confirmed_goal_id == confirmed_goal_id
            and existing.confirmed_revision == confirmed_revision
        ):
            return current
        now = self._now()
        updated = current.model_copy(
            update={
                "verification": GoalVerification(
                    state=state,
                    reason=trimmed_reason,
                    checked_at=now,
                    evidence=evidence_list,
                    source=source,
                    confirmed_goal_id=confirmed_goal_id,
                    confirmed_revision=confirmed_revision,
                ),
                "revision": current.revision + 1,
                "updated_at": now,
            }
        )
        self._log.goal_change(
            updated,
            operation="verify",
            turn=turn if turn is not None else self._log.last_turn(),
            step=step,
        )
        return updated


__all__ = ["SessionGoalService", "fold_goal"]
