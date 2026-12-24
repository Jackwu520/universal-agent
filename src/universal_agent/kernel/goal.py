"""目标（goal）的数据契约与状态机。

**它和 todo 不是一回事，别合并。** todo 回答"这件事分几步、现在第几步"；goal 回答
"这件事怎样算做完、现在还算不算在做"。前者每几步就重写一次，后者可能几十轮不变。
把它们合成一个东西，结果是：改一步计划就得重发一遍目标，而目标一改，历史里的
"用户当初到底要什么"就没了。

设计取自 DSH `packages/goal` 的三条硬约束（自动续跑轮由
`task/driver.py` + `bootstrap/persistent.py` 承载，本文件只管状态机）：

1. **一个会话最多一个当前目标。** 未完成的（active / paused / blocked）必须先
   edit / pause / complete / block / clear，才能建新的。允许多个目标并存的结果是
   模型同时朝两个方向使劲，而两边都只做一半——日志里看不出任何异常。
2. **变更是带修订号的事件（CAS）。** 调用方必须带上一次读到的 `revision`，
   不匹配就报 `GOAL_STALE` 而不是覆盖。这是为了防住"模型拿着三轮前的视图改目标"：
   它以为自己改了目标，实际改的是已经被用户换掉的那个。
3. **状态机只管相位，不管调度。** `active / paused / blocked / complete` 是事实；
   "要不要自动接着干"是另一个决定（DSH 放在 `goal-round-driver`），在装配层由
   后台任务驱动实现，本文件不 import 任何调度代码。

**完成验证（FIX-R1 / P0-D）的权威边界**：
"模型认为完成"、"工具成功执行"、"实际产物存在"都不能单独证明"用户目标与验收条件
真正满足"。权威验收条件（`GoalAcceptance`）的可信入口只有两类：用户/API 直接设定，
或模型通过 `update_goal` 提议 `command_exit_zero` 经 R4 审批通过后写入（仅可补空，
文件类条件仍只允许用户/API 设定）。模型不能降低、覆盖或删除已有验收条件，也不能
通过 edit/clear 篡改用户目标或删除未通过核验的目标。系统核验器直接读取实际环境并与
权威条件比较。

为什么放在 kernel：tools（参数与回显）、session（事件载荷）、product（接口与前端）
三边都要用，放任何一侧都会逼出反向依赖——和 `todo.py` 同一个理由。
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field, model_validator

from universal_agent.kernel.errors import (
    AgentError,
    ErrorCode,
)

# 自动续跑的轮数上限。老日志里没有这个键，读出来就是默认值；
# 后台驱动按 `rounds_started / max_rounds` 做轮次预算。
DEFAULT_MAX_ROUNDS = 256

_OBJECTIVE_MAX = 2_000
_BLOCKER_MAX = 500
_ACCEPTANCE_NOTE_MAX = 500
_ACCEPTANCE_PATH_MAX = 500
_ACCEPTANCE_VALUE_MAX = 20_000
_ACCEPTANCE_COMMAND_MAX = 4_000
_ACCEPTANCE_COMMAND_TIMEOUT_MAX = 600
_ACCEPTANCE_MAX_CONDITIONS = 20
_ACCEPTANCE_SOURCE_MAX = 120

# 模型经 R4 审批补写的命令型验收条件的来源标记（可辨识、可审计）。
MODEL_APPROVED_ACCEPTANCE_SOURCE = "model:approved"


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


class GoalOrigin(StrEnum):
    """目标的来源 / 操作者身份（用于权限边界，不是展示标签）。

    - `USER`：用户或可信创建入口（CLI/API/装配种子）；它可以设定/修改/清除任意
      权威验收条件，也可以清除已完成（含未核验）的目标。
    - `MODEL`：模型通过 `update_goal` 工具操作。默认值取 `MODEL`（fail-closed：
      忘记传身份时按权限更小的一方处理）。模型只能在 create 或目标尚无验收条件时，
      经 R4 审批后补上 `command_exit_zero` 命令型条件（`acceptance_approved=True`），
      不能修改/覆盖/删除已有验收条件，也不能设定文件类条件。
    """

    USER = "user"
    MODEL = "model"


class VerificationState(StrEnum):
    """完成声明的核验状态。

    `update_goal(action="complete")` 只产生一个**完成声明**，不是已经验证的事实。
    核验由独立于模型的核验器依据**可信验收条件**读取实际环境完成：
    - `DECLARED`：模型已声明完成，尚未核验（待核实）；
    - `VERIFIED`：核验通过（全部权威验收条件满足，或用户人工确认）；
    - `UNVERIFIED`：核验未通过或无法自动判断（保留原因，等待人工确认）。
    """

    DECLARED = "declared"
    VERIFIED = "verified"
    UNVERIFIED = "unverified"


class VerificationSource(StrEnum):
    """核验结论的来源，用于区分程序自动核验与人工确认（可审计）。"""

    PROGRAM = "program"
    MANUAL = "manual"


class AcceptanceKind(StrEnum):
    """权威验收条件的类型。

    文件类（file_exists / file_equals / file_contains）直接读取实际环境；
    `command_exit_zero` 执行一条命令并要求退出码为 0。命令型条件只允许来自
    权威目标验收（`GoalAcceptance`）：可信入口 = 用户/API 直接设定，或模型经
    R4 审批后通过 `update_goal` 写入的 `command_exit_zero`（仅补空）。文件类条件
    仍只允许用户/API 设定。核验器只在明确放行的入口执行命令，其他入口 fail-closed
    拒绝。
    """

    FILE_EXISTS = "file_exists"
    FILE_EQUALS = "file_equals"
    FILE_CONTAINS = "file_contains"
    COMMAND_EXIT_ZERO = "command_exit_zero"


class AcceptanceCondition(BaseModel):
    """一条验收条件：路径相对于会话工作区，只能落在工作区内。

    - `file_exists`：目标文件必须存在；
    - `file_equals`：目标文件必须是 UTF-8 文本且内容与 `value` 完全一致；
    - `file_contains`：目标文件必须是 UTF-8 文本且包含 `value`；
    - `command_exit_zero`：在 `path`（相对工作区的目录，`"."` 表示工作区根）下
      执行 `command`，退出码必须为 0；`timeout_s` 可空，空按默认 120 秒。
      该类型只允许来自权威目标验收：用户/API 直接设定，或模型经 R4 审批后通过
      `update_goal` 写入（仅可补空）；模型不能自行设定。
    """

    kind: AcceptanceKind
    path: str = Field(min_length=1, max_length=_ACCEPTANCE_PATH_MAX)
    value: str | None = Field(default=None, max_length=_ACCEPTANCE_VALUE_MAX)
    # 命令型条件专用字段；文件类条件不允许携带（见校验器）。
    # exclude_if：None 时不进入 JSON（旧文件类条件的序列化形状保持不变）。
    command: str | None = Field(
        default=None,
        max_length=_ACCEPTANCE_COMMAND_MAX,
        exclude_if=lambda value: value is None,
    )
    timeout_s: int | None = Field(
        default=None,
        ge=1,
        le=_ACCEPTANCE_COMMAND_TIMEOUT_MAX,
        exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def _check_value(self) -> AcceptanceCondition:
        if self.kind is AcceptanceKind.COMMAND_EXIT_ZERO:
            if self.value is not None:
                raise ValueError("command_exit_zero 不接受 value（退出码由命令本身决定）")
            if self.command is None or not self.command.strip():
                raise ValueError("command_exit_zero 需要非空的 command")
            return self
        if self.command is not None:
            raise ValueError(
                f"{self.kind.value} 不接受 command（只有 command_exit_zero 可执行命令）"
            )
        if self.timeout_s is not None:
            raise ValueError(
                f"{self.kind.value} 不接受 timeout_s（只有 command_exit_zero 需要超时）"
            )
        if self.kind is AcceptanceKind.FILE_EXISTS:
            if self.value is not None:
                raise ValueError("file_exists 不接受 value")
        elif self.value is None:
            raise ValueError(f"{self.kind.value} 需要 value（期望的文本内容）")
        return self


class GoalAcceptance(BaseModel):
    """权威验收条件：由用户/API 直接设定，或模型经审批补写的命令型条件，带来源与版本。

    `version` 在每次用户明确的修改后 +1（模型经审批补空时也从 1 起算）；历史版本保留在
    会话事件日志里。
    `conditions` 为空表示没有可自动判断的权威条件 → 完成声明只能等待人工确认。
    """

    conditions: list[AcceptanceCondition] = Field(
        default_factory=list, max_length=_ACCEPTANCE_MAX_CONDITIONS
    )
    source: str = Field(default="user", max_length=_ACCEPTANCE_SOURCE_MAX)
    version: int = Field(default=1, ge=1)
    note: str | None = Field(default=None, max_length=_ACCEPTANCE_NOTE_MAX)
    created_at: str = ""
    updated_at: str = ""

    @property
    def authoritative(self) -> bool:
        return bool(self.conditions)


class GoalVerification(BaseModel):
    """一次核验的快照：状态 + 原因 + 证据摘要 + 来源 + 人工确认审计字段。"""

    state: VerificationState = VerificationState.DECLARED
    reason: str = Field(default="", max_length=500)
    checked_at: str = ""
    evidence: list[str] = Field(default_factory=list, max_length=20)
    # 结论来源：程序自动核验（program）还是用户人工确认（manual）。
    source: VerificationSource = VerificationSource.PROGRAM
    # 人工确认的审计锚点：被确认的目标 ID 与修订版本（程序核验时为空）。
    confirmed_goal_id: str | None = None
    confirmed_revision: int | None = None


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
    # 权威验收条件。旧日志没有该字段 → None（只能等待人工确认，不能自动 verified）。
    acceptance: GoalAcceptance | None = None
    # 目标来源。旧日志没有该字段 → 按 user 处理（更保守：模型不能改/清用户目标）。
    created_by: GoalOrigin = GoalOrigin.USER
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
        # 权威验收条件：author=USER 的可信入口直接提供；模型默认不能设（传则拒绝），
        # 只有工具 handler 在 R4 审批通过后传 `acceptance_approved=True` 才能补写
        # command_exit_zero（模型不可控该参数）。
        acceptance: Sequence[AcceptanceCondition] | None = None,
        acceptance_source: str = "user",
        acceptance_note: str | None = None,
        acceptance_approved: bool = False,
        # 操作者身份：默认按权限更小的 MODEL 处理（fail-closed）。
        author: GoalOrigin = GoalOrigin.MODEL,
        # turn/step 只用于把变更归属到某个位置，进不了状态机。
        # 放进 Protocol 是因为实现里有——原型漏掉一个关键字，调用方就编不过。
        turn: int | None = None,
        step: int | None = None,
    ) -> Goal | None: ...


def _clip(text: str, limit: int = 40) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _normalize(text: str | None) -> str:
    return " ".join((text or "").split())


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


def _build_acceptance(
    current: Goal | None,
    now: str,
    conditions: Sequence[AcceptanceCondition],
    *,
    source: str,
    note: str | None,
    version: int,
) -> GoalAcceptance | None:
    items = list(conditions)
    if not items:
        return None
    created_at = current.acceptance.created_at if current and current.acceptance else now
    return GoalAcceptance(
        conditions=items,
        source=source,
        version=version,
        note=note,
        created_at=created_at,
        updated_at=now,
    )


def _check_model_acceptance(conditions: Sequence[AcceptanceCondition]) -> None:
    """校验模型经审批提供的验收条件：只能是非空的 command_exit_zero 列表。

    空列表视为试图删除/无效；文件类条件仍只允许用户/API 设定。
    """
    items = list(conditions)
    if not items:
        raise GoalError("验收条件不能为空：模型不能借此设置或删除验收条件。")
    if len(items) > _ACCEPTANCE_MAX_CONDITIONS:
        raise GoalError(f"验收条件最多 {_ACCEPTANCE_MAX_CONDITIONS} 条。")
    for condition in items:
        if condition.kind is not AcceptanceKind.COMMAND_EXIT_ZERO:
            raise GoalError(
                "模型只能经审批设定 command_exit_zero 命令型验收条件，"
                "文件类条件只能由用户/API 设定。"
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
    acceptance: Sequence[AcceptanceCondition] | None = None,
    acceptance_source: str = "user",
    acceptance_note: str | None = None,
    acceptance_approved: bool = False,
    author: GoalOrigin = GoalOrigin.MODEL,
) -> Goal | None:
    """纯函数：给定当前状态与动作，算出下一个状态。

    返回 `None` 只有一个含义——**目标被清掉了**（`clear`）。调用方据此决定是写
    "新快照"还是写"墓碑"，不需要再猜一次。

    `author` 默认 `MODEL`（权限更小）：模型不能修改/删除已有验收条件、不能改目标原文、
    不能清除用户目标或已完成（含未核验）的目标。`acceptance_approved=True` 只由工具
    handler 在 R4 审批通过后传入：模型可以 create 带条件，或在目标尚无任何验收条件时
    补上 command_exit_zero；文件类条件与已有验收条件仍只允许用户/API 修改。
    """
    if action is GoalAction.CREATE:
        text = _normalize(objective)
        if not text:
            raise GoalError("create 需要 objective（一句话说清做完的标志）。")
        if acceptance is not None and author is not GoalOrigin.USER:
            if not acceptance_approved:
                raise GoalError("模型不能设定权威验收条件：验收条件只能由用户/可信入口提供。")
            _check_model_acceptance(acceptance)
        if current is not None and not current.finished:
            raise GoalError(
                f"已有一个未完成的目标（{current.phase}）：{_clip(current.objective)}。"
                '先用 action="edit" 改它，或 action="clear" 结束它，再建新的。'
                "不要同时推进两个目标。",
                details={"goal_id": current.id, "revision": current.revision},
            )
        built: GoalAcceptance | None = None
        if acceptance is not None:
            # USER 可信入口直接提供；模型侧仅接受已通过 R4 审批的 command_exit_zero（上方已校验）。
            built = _build_acceptance(
                None, now, acceptance, source=acceptance_source, note=acceptance_note, version=1
            )
        return Goal(
            id=new_id,
            objective=text,
            phase=GoalPhase.ACTIVE,
            max_rounds=max_rounds or DEFAULT_MAX_ROUNDS,
            acceptance=built,
            created_by=author,
            created_at=now,
            updated_at=now,
        )

    if current is None:
        raise GoalError(f'当前没有目标，{action} 无从谈起。要立新目标用 action="create"。')
    _require_revision(current, revision)

    # 防御直接调用：模型只能在 create/edit 携带验收条件（工具层参数校验也会先拒）。
    if action is not GoalAction.EDIT and author is not GoalOrigin.USER and acceptance is not None:
        raise GoalError("模型只能在 create/edit 使用验收条件参数。")

    if action is GoalAction.CLEAR:
        if author is not GoalOrigin.USER:
            if current.finished:
                raise GoalError(
                    "模型不能清除已完成的目标（包括未通过核验、等待人工确认的完成声明）；"
                    "是否保留或清除由用户决定。",
                    details={"goal_id": current.id, "revision": current.revision},
                )
            if current.created_by is GoalOrigin.USER or current.acceptance is not None:
                raise GoalError(
                    "模型不能清除用户创建的目标或带有权威验收条件的目标；"
                    "如目标确实不再适用，请向用户说明，由用户执行 /goal clear 或修改。",
                    details={"goal_id": current.id, "revision": current.revision},
                )
        return None

    if action is GoalAction.EDIT:
        # 模型不能改已完成的目标；用户/可信入口可以（用于修正目标原文或验收条件，
        # 改后旧核验结论作废，见下方 verification=None）。
        if current.finished and author is not GoalOrigin.USER:
            raise GoalError("已完成的目标不能再编辑；需要新目标请先 clear 再 create。")
        text = _normalize(objective)
        changes: dict[str, object] = {}
        if author is not GoalOrigin.USER:
            if acceptance is not None:
                if not acceptance_approved:
                    raise GoalError(
                        "模型不能修改或删除验收条件：验收条件只能由用户/可信入口更改。",
                        details={"goal_id": current.id, "revision": current.revision},
                    )
                _check_model_acceptance(acceptance)
                if current.acceptance is not None and current.acceptance.conditions:
                    # 仅补空：用户设定的或此前批准的验收条件，模型不能覆盖或删除。
                    raise GoalError(
                        "目标已有验收条件：模型不能覆盖或删除已有验收条件，请由用户/API 修改。",
                        details={"goal_id": current.id, "revision": current.revision},
                    )
            if text and text != current.objective:
                raise GoalError(
                    "模型不能修改目标原文：目标由用户/可信入口设定。"
                    "可以调整计划（todo_write）、执行策略或轮数预算。",
                    details={"goal_id": current.id, "revision": current.revision},
                )
            if max_rounds is None and acceptance is None:
                raise GoalError("edit 至少要改一样：max_rounds。")
            if max_rounds is not None:
                changes["max_rounds"] = max_rounds
            if acceptance is not None:
                prev_version = current.acceptance.version if current.acceptance is not None else 0
                changes["acceptance"] = _build_acceptance(
                    current,
                    now,
                    acceptance,
                    source=acceptance_source,
                    note=acceptance_note,
                    version=prev_version + 1,
                )
            if "acceptance" in changes and current.finished:
                # 模型到不了 finished 分支（上方已拒绝），此处只为与用户分支保持一致。
                changes["verification"] = None
            return _next(current, now, **changes)

        # 可信用户入口：可改目标原文 / 轮数 / 验收条件；改原文或验收条件 → 作废旧核验结论。
        if text and text != current.objective:
            changes["objective"] = text
        if max_rounds is not None:
            changes["max_rounds"] = max_rounds
        if acceptance is not None:
            prev_version = current.acceptance.version if current.acceptance is not None else 0
            changes["acceptance"] = _build_acceptance(
                current,
                now,
                acceptance,
                source=acceptance_source,
                note=acceptance_note,
                version=prev_version + 1,
            )
        if not text and max_rounds is None and acceptance is None:
            raise GoalError("edit 至少要改一样：objective、max_rounds 或验收条件。")
        if ("objective" in changes or "acceptance" in changes) and current.finished:
            changes["verification"] = None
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
        # 这里只登记"完成声明"。真正的核验由驱动层依据权威验收条件读取实际环境完成并
        # 持久化（`VerificationState.VERIFIED` / `UNVERIFIED`）；模型无法自行把状态
        # 改成已核验，也不能伪造人工确认来源。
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


def amend_goal(
    current: Goal,
    *,
    now: str,
    revision: int | None,
    objective: str | None = None,
    max_rounds: int | None = None,
    acceptance: Sequence[AcceptanceCondition] | None = None,
    acceptance_source: str = "user",
    acceptance_note: str | None = None,
) -> Goal:
    """用户/可信入口修改目标定义或验收条件（可作用于已完成目标）。

    - 必须带当前 revision（CAS）；
    - 验收条件每次替换都 `version + 1`，`updated_at` 刷新，历史保留在事件日志里；
    - 目标原文或验收条件变化 → 原核验结论作废（`verification=None`），需要重新核验
      或人工确认，不能把旧结论继续挂在改过的目标上。
    """
    _require_revision(current, revision)
    text = _normalize(objective)
    changes: dict[str, object] = {}
    invalidate = False
    if text and text != current.objective:
        changes["objective"] = text
        invalidate = True
    if max_rounds is not None:
        changes["max_rounds"] = max_rounds
    if acceptance is not None:
        prev_version = current.acceptance.version if current.acceptance is not None else 0
        changes["acceptance"] = _build_acceptance(
            current,
            now,
            acceptance,
            source=acceptance_source,
            note=acceptance_note,
            version=prev_version + 1,
        )
        invalidate = True
    if not changes:
        raise GoalError("没有要修改的内容：objective、max_rounds、验收条件至少提供一项。")
    if invalidate and current.phase is GoalPhase.COMPLETE:
        changes["verification"] = None
    return _next(current, now, **changes)


__all__ = [
    "DEFAULT_MAX_ROUNDS",
    "MODEL_APPROVED_ACCEPTANCE_SOURCE",
    "AcceptanceCondition",
    "AcceptanceKind",
    "Goal",
    "GoalAcceptance",
    "GoalAction",
    "GoalError",
    "GoalOrigin",
    "GoalPhase",
    "GoalService",
    "GoalStaleError",
    "GoalVerification",
    "VerificationSource",
    "VerificationState",
    "amend_goal",
    "transition",
]
