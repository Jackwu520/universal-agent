"""来源校验：一条经历声称的出处，是不是真的存在、真的是它的。

## 为什么必须由服务端校验

模型能编出任何 `session_id` 和 `seq`，但编不出**当前这个会话的事件日志**。所以
`Origin` 的三个字段里，`session_id` 由 `ToolContext` 给、`turn` 由服务端事件推、`seqs`
虽然来自调用方，却必须逐条落在某份真实日志里。校验放在这一层，而不是放在工具参数
的 pydantic 里：参数校验只能看形状，"这个 seq 在这份日志里到底存不存在、是不是
`compaction` 这种派生文本"只有读过日志才知道。

## 两层职责

- `verify_origin(events, ...)` 是**纯函数**：给一份已经确定归属的会话事件，判断 seqs
  是否成立。不读盘、不认 session_id 的真假——那是调用方的事。
- `verify_origin_in(reader, ...)` 负责"去读哪一份日志"。它只接受两种答案：
  当前会话，或者**当前会话的父会话**。父会话 id 从 `SessionMeta.parent_session` 读，
  不由调用方传，所以"子会话自己指定一个更权威的父会话"这条路径在代码里不存在。

分层上这里比 `memory` 高半格：`Origin` 这个模型定义在
`memory/store.py`，这里 import 它（同一坐标，方向合法）。
反过来的那条边**不允许**存在——`store.py` 只看到一个 `OriginVerifier` Protocol，
它不知道 session 层长什么样，否则记忆的存储就会开始依赖会话事实。

## 跨轮证据：窗口是**显式参数**，不是默认宽容

`failure_then_success` 允许"第 3 轮踩坑、第 4 轮改好"，所以一组证据本来就可能横跨
两轮。但放宽轮次校验和取消轮次校验只差一点：把 `turn` 传 `None` 让校验器自己推，
等于任何一轮的任意合法事件都能塞进来，"这条经历属于第 5 轮"就成了一句没人核过的话。

所以这里做成一个**默认 0 的显式窗口**：

- `span=0`（默认）＝每个 seq 必须正好落在断言的那一轮；后台提炼按信号种类给窗口。
  主对话的 `experience_write` 由装配层传 `span=1`（允许回看一轮，锚点仍需兑现）。
- `span>0` ＝每个 seq 的真实轮次必须落在 `[turn - span, turn]` 内，**并且至少有一条
  证据正好落在 `turn`**（锚点必须被兑现，否则 `turn` 只是装饰）。
- 窗口只放宽**轮次**：存在性、类型白名单、整体拒绝一条都不松。

宽度按信号种类给（`ORIGIN_TURN_SPAN`），不搞"统一放宽一圈"——放宽的宽度必须严格
等于证据的语义宽度，多一格都是白送。`Origin.turn` 记的仍是**锚点轮次**（信号所在的
那一轮），逐条的轮次在 `VerifiedOrigin.evidence` 里，不落盘。

## 证据必须能唯一归属到某一次执行

`tool/result` 自己的载荷里没有轮次，它的轮次来自"它回答的那次调用"。所以归属是
一条硬约束：**能唯一确定才能当证据，不能唯一确定必须拒绝**。载荷坏掉、或者它指向的
那次调用根本不在日志里（日志被截断）时，按"它排在哪两个 `turn/start` 之间"推出来
的轮次只是位置，不是事实——恢复时补写的合成结果正好会让位置推断指向错误的一轮。
这类 seq 会被 `TURN_UNCERTAIN` 整体拒绝，而不是"先收下再猜一轮"。

## 校验失败一律整体拒绝

不做"过滤掉非法的、留下合法的"：那会让一条来源被削过的经历看起来完整，而事后没人
能分辨"它只有两条证据"与"它有五条、三条被悄悄丢了"。所以所有问题一次报全，一个
不落。错误信息只说 seq 号与事件类型，不涉及任何会话正文，也不带文件路径。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol

from universal_agent.experience.digest import ExperienceDigest
from universal_agent.experience.signals import (
    LOOKBACK_TURNS,
    SignalKind,
)
from universal_agent.kernel.errors import (
    ErrorCode,
    SessionError,
)
from universal_agent.kernel.ids import SessionId
from universal_agent.memory.store import (
    Origin,
    OriginVerifier,
)
from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
    int_field,
    message_tool_call_id,
)
from universal_agent.session.store import SessionMeta

# 去哪一份日志里找 seqs。它不是调用参数，而是**装配参数**：
# `experience_write` 拿到的是 `"self"`；后台提炼子会话的工具集拿到的是 `"parent"`。
# 让调用方在运行时选，模型就有机会选到"更权威的那份日志"。
OriginScope = Literal["self", "parent"]

# 可以作为经验证据的事件类型。
#
# 判定标准只有一条：**这条事件是不是"发生过的事"**。模型的措辞、系统的注解、
# 一次 LLM 重试都不是——它们要么是循环论证（拿自己的话证明自己），要么是派生文本。
ORIGIN_EVENT_TYPES: frozenset[SessionEventType] = frozenset(
    {
        # 执行事实：调了什么、实际执行参数、结果是什么。经验的主体就是这几段。
        SessionEventType.TOOL_CALL,
        SessionEventType.TOOL_RESULT,
        # 用户的决定：这是唯一"证据就是用户原话"的一类，最强的证据。
        SessionEventType.APPROVAL_ASKED,
        SessionEventType.APPROVAL_DECIDED,
        SessionEventType.USER_MESSAGE,
        # 计划：流程类经历要能被复核"它当时真有这几步、真都做完了"。
        SessionEventType.TODO_UPDATE,
        # 目标变更与轮次收尾：都是记录下来的结论（"这轮以 completed 结束"），
        # 而不是谁的叙述。
        SessionEventType.GOAL_CHANGE,
        SessionEventType.TURN_END,
    }
)

# 被明确排除的类型，每个都要能说出理由。与 `ORIGIN_EVENT_TYPES` 一起构成**穷尽分类**：
# 新增一种事件类型时，`test_every_event_type_is_classified` 会红，逼着做一次判断，
# 而不是让新类型悄悄继承"默认可以当证据"。
ORIGIN_EXCLUDED_TYPES: dict[SessionEventType, str] = {
    SessionEventType.COMPACTION: "系统对历史的摘要，是派生文本；拿它当证据等于让摘要自证",
    SessionEventType.CONTEXT_TRIMMED: "预算裁剪的产物，同样是派生文本",
    SessionEventType.ASSISTANT_MESSAGE: "模型自己的话。拿它证明自己的结论是循环论证",
    SessionEventType.SYSTEM_MESSAGE: "系统提示词，是被配置的东西，不是发生过的事",
    SessionEventType.DEVELOPER_MESSAGE: "开发者约束，同上",
    SessionEventType.TURN_START: "只说明一轮开始了，不承载任何可复核的事实",
    SessionEventType.TOOL_START: (
        "只说明 dispatch 开始了，没有结果；把它当证据会让'跑了一半就崩'看起来像跑完了"
    ),
    SessionEventType.STEP_START: "骨架事件；允许它会让'引用一堆骨架'看起来像有很多证据",
    SessionEventType.STEP_END: "骨架事件，理由同上",
    SessionEventType.LLM_RETRY: "模型调用重试，与工具执行无关；拿它当经历证据会把网络抖动写成经验",
    SessionEventType.SESSION_CREATED: "会话元信息，不指向任何一次执行",
    SessionEventType.TASK_MEMORY: (
        "任务工作记忆的投影事件（程序登记或模型笔记），是派生索引而非执行事实；"
        "证据应指向原始工具结果或用户消息"
    ),
    SessionEventType.TASK_LIFECYCLE: "任务边界控制面事件，只记录归属切换/释放，不承载执行结果",
    SessionEventType.PLAN_MODE: (
        "规划模式开关控制面事件，只记录模式切换；切换本身已有 tool/call 与 tool/result 可引"
    ),
    SessionEventType.CONTEXT_DIAGNOSTIC: "上下文装配与预算诊断记录，纯观测信息，不能当证据",
    SessionEventType.GROUP_PAUSED: "群聊暂停/恢复控制面事件，只记录暂停状态与操作者，不承载执行结果",
    SessionEventType.GROUP_DISPATCH: (
        "群聊派发记录，只说明向哪些参与者发起了调用，不含调用结果；证据应指向实际执行事件"
    ),
    SessionEventType.GROUP_TURN: (
        "群聊参与者轮次汇总（状态与输出子会话），是聚合视图而非原始执行事实；"
        "原始证据在参与者输出子会话的工具结果与用户消息里"
    ),
    SessionEventType.GROUP_TASK: (
        "写任务流转记录（领取/提交/合并/拒绝），是控制面状态；diff 与变更台账才是可复核事实"
    ),
}

# 哪种信号允许证据跨轮、跨几轮。**必须逐条给，不能统一放宽**：
# 放宽一圈"反正都在窗口里"就等于把"属于哪一轮"换成"大概其属于这一段"，而轮次
# 正是把一条经验钉到某次执行上的那颗钉子。
#
# 目前只有 `failure_then_success` 需要：它在 `signals.py` 里配对时只要求**成功**
# 那次在当轮，失败那一次可以往回最多 `LOOKBACK_TURNS` 轮。另外三种信号按实现本来
# 就把证据限制在当轮（`rejected.turn == turn`、`attempt.turn == turn`、`in_turn`
# 过滤），给它们开窗口纯属白送。
#
# 宽度直接取材于 `LOOKBACK_TURNS`，不复制常量：检测口径与校验口径一旦分家，
# 症状会是"信号检出来了，来源却验不过"，而两边单独看都自洽。
ORIGIN_TURN_SPAN: dict[SignalKind, int] = {
    SignalKind.FAILURE_THEN_SUCCESS: LOOKBACK_TURNS,
}


def origin_turn_span(kind: str) -> int:
    """某类信号允许的回看轮数。认不出来的类型按 0 处理（严格单轮）。

    `ExperienceDigest.kind` 是字符串而不是枚举（它要能从旧日志里读出来），所以这里
    得容错。**容错的方向是收紧**：一个陌生的 kind 拿不到窗口，而不是拿到"随便几轮"。
    """
    try:
        signal_kind = SignalKind(kind)
    except ValueError:
        return 0
    return ORIGIN_TURN_SPAN.get(signal_kind, 0)


class OriginDenial(StrEnum):
    """拒绝原因。稳定标识：日志与测试读它，人读 `detail`。"""

    EMPTY = "empty"
    SEQ_INVALID = "seq_invalid"
    SEQ_MISSING = "seq_missing"
    DUPLICATE = "duplicate"
    EVENT_TYPE = "event_type"
    TURN_MISMATCH = "turn_mismatch"
    # 轮次**定不下来**（不是定错了）。`tool/result` 只能靠"它回答的那次调用"定位，
    # 载荷坏掉或者那条调用不在日志里时就无从定位；这时按位置推出来的轮次是猜的，
    # 而"猜"不该出现在一条要落盘的出处里。与 `TURN_MISMATCH` 分开报，是因为
    # 修法完全不同：前者要补日志或换证据，后者要改 seq。
    TURN_UNCERTAIN = "turn_uncertain"
    SESSION_UNKNOWN = "session_unknown"
    SESSION_UNREADABLE = "session_unreadable"
    PARENT_UNKNOWN = "parent_unknown"


@dataclass(frozen=True, slots=True)
class OriginProblem:
    reason: OriginDenial
    detail: str


class OriginRejected(ValueError):
    """来源不成立。

    继承 `ValueError` 是刻意的：`build_memory_tools` 的 handler 本来就把 `ValueError`
    翻成"工具失败"，于是**记忆层不需要 import 这个类**，校验逻辑可以独立演进。
    抛穿工具边界会让整个 turn 挂掉，而来源校验失败只是"这条不能记"，不是"这一轮废了"。
    """

    def __init__(self, problems: Sequence[OriginProblem]) -> None:
        self.problems: tuple[OriginProblem, ...] = tuple(problems)
        super().__init__(
            "origin rejected: " + "; ".join(f"{p.reason}: {p.detail}" for p in self.problems)
        )


@dataclass(frozen=True, slots=True)
class OriginEvidence:
    """一个通过校验的 seq 以及它被判定属于哪一轮。测试与日志用它，不作为持久化。"""

    seq: int
    turn: int
    event_type: SessionEventType


@dataclass(frozen=True, slots=True)
class VerifiedOrigin:
    """校验通过的结果。`origin` 就是要落进 `ExperienceMeta.origin` 的那一份。"""

    origin: Origin
    evidence: tuple[OriginEvidence, ...]

    @property
    def seqs(self) -> tuple[int, ...]:
        return self.origin.seqs


class SessionReader(Protocol):
    """只需要读的两个能力。`JsonlStore` 结构上直接满足它，不必改一行现有代码。"""

    async def load(self, session_id: SessionId) -> Sequence[SessionEvent]: ...

    async def read_meta(self, session_id: SessionId) -> SessionMeta: ...


# ------------------------------------------------------------------ 纯校验


def seq_turns(events: Sequence[SessionEvent]) -> dict[int, int]:
    """seq -> 它属于哪一轮。**纯视图**：定不下来的那颗也会有一个数（见下）。

    四种来源，优先级从高到低：

    1. 事件自己带了 `turn`（`tool/call`、`todo/update`、`turn/end` 等控制面事件都有）；
    2. 带了 `tool_call_id` 但没有 `turn`（`approval/asked` / `approval/decided`）——
       去问它审批的那次调用在哪一轮，比按位置猜准。这类事件由构造保证与调用同轮
       （审批写在执行之前），所以"查不到就按位置"在这里不是猜测，是同一件事的
       另一种算法。
    3. `tool/result`：`data` 里两个字段都没有，`tool_call_id` 在消息载荷上——去问它
       **回答的**那次调用在哪一轮。一条结果的真实轮次是"它回答的那次执行"，不是
       "它落在哪两个 `turn/start` 之间"；会话恢复时 `repair` 会补写合成结果，那些结果
       确实可能出现在下一轮开始之后，位置推断会把它们记到错误的一轮。
    4. 都没有（`user/message`）——按位置推：落在哪两个 `turn/start` 之间就是哪一轮。
       靠文本猜不可行，同一句话可以出现在任意两轮里。

    第 3 类在我不到调用时**仍然写一个位置推出来的数**，但这个数只是"日志里它排在
    哪儿"，不是"它属于哪一轮"。想知道哪些是这种，用 `uncertain_seqs`；`verify_origin`
    会据此拒绝它们当证据。
    """
    return _walk_turns(events)[0]


def uncertain_seqs(events: Sequence[SessionEvent]) -> frozenset[int]:
    """轮次**定不下来**的 seq。

    目前只有一种：`tool/result` 说不清自己回答的是哪次调用——载荷坏了（`data` 与
    消息载荷都读不出 `tool_call_id`），或者它指向的那次调用不在日志里（日志被截断）。

    为什么不许按位置兜底：位置看似"就在这两个 turn/start 之间"，但恢复时补写的合成
    结果正好会违反它。一条被记到错误轮次的证据，会让整条经历的"属于第 N 轮"变成
    一句没人核过的话——而校验存在的意义就是让这句话可核。宁可少一条证据，不可多
    一条猜的：`verify_origin` 拿到这里面的 seq 一律拒绝。
    """
    return _walk_turns(events)[1]


def _walk_turns(events: Sequence[SessionEvent]) -> tuple[dict[int, int], frozenset[int]]:
    """一遍扫完：seq -> 轮次，以及其中哪些轮次是猜的。"""
    turns: dict[int, int] = {}
    unsure: set[int] = set()
    by_call: dict[str, int] = {}
    current = 0
    for event in events:
        if event.type is SessionEventType.TURN_START:
            current = int_field(event.data, "turn", current)
        own = event.data.get("turn")
        if isinstance(own, int) and not isinstance(own, bool):
            turn = own
        else:
            call_id = _answering_call(event)
            if call_id is not None and call_id in by_call:
                turn = by_call[call_id]
            else:
                turn = current
                # 结果必须能唯一归属到一次调用。归属不了就记成"不确定"：位置数照写
                # （`seq_turns` 是纯视图，读者要能看出它排在哪儿），但它不再有资格
                # 当证据。审批事件不在此列——它写在执行之前，位置就是它的轮次。
                if event.type is SessionEventType.TOOL_RESULT:
                    unsure.add(event.seq)
        turns[event.seq] = turn
        if event.type is SessionEventType.TOOL_CALL:
            raw_call_id = event.tool_call_id()
            if isinstance(raw_call_id, str):
                by_call[raw_call_id] = turn
    return turns, frozenset(unsure)


def _answering_call(event: SessionEvent) -> str | None:
    """这条事件属于哪一次调用（问得出来时）。

    `tool/call`、`approval/*` 把 `tool_call_id` 放在 `data` 里，`tool/result` **没有**：
    它在消息载荷的 `ToolResultMessage` 上。只去 `data` 上找会静默拿到 `None`，然后把
    结果算成"落在哪两个 `turn/start` 之间"——正常日志里两者恰好相同，所以这个错看不
    出来。

    `None` 在这里只表示"这次问不出来"，**不表示可以退回位置推断**：要不要兜底由调用方
    按事件类型决定（`_walk_turns` 对 `tool/result` 的处理是"问不出来就标记为不确定"）。
    """
    call_id = event.tool_call_id(message="none")
    if isinstance(call_id, str):
        return call_id
    if event.type is not SessionEventType.TOOL_RESULT:
        return None
    try:
        message = event.message()
    except SessionError:
        return None
    return message_tool_call_id(message)


def verify_origin(
    events: Sequence[SessionEvent],
    *,
    session_id: str,
    seqs: Sequence[int],
    turn: int | None,
    span: int = 0,
) -> VerifiedOrigin:
    """一份日志 + 一组 seq，判断这组 seq 能不能作为出处。

    `session_id` 只是**写进结果**，不参与判断：这份 `events` 属于谁，由调用方
    （`verify_origin_in`）负责确认。这样这个函数保持纯函数——它不读盘，也不认 id。

    `span` 是"允许往回看几轮"，默认 0（必须正好落在 `turn`）。它只放宽轮次：存在性、
    类型白名单、整体拒绝一律照旧。给了 `span` 就必须至少有一条证据落在 `turn` 本身，
    否则 `turn` 只是个没人兑现的数字。
    """
    problems: list[OriginProblem] = []
    accepted: list[int] = []
    for raw in seqs:
        # `bool` 是 `int` 的子类：`True` 会被当成 seq 1，必须显式排除。
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            problems.append(
                OriginProblem(OriginDenial.SEQ_INVALID, f"{raw!r} 不是合法 seq（须为非负整数）")
            )
            continue
        accepted.append(raw)

    if not accepted and not problems:
        problems.append(
            OriginProblem(
                OriginDenial.EMPTY,
                "没有引用任何事件：不可复核的出处不算出处，这条若只是普通结论请用 memory_write",
            )
        )

    if len(set(accepted)) != len(accepted):
        repeated = sorted({seq for seq in accepted if accepted.count(seq) > 1})
        problems.append(
            OriginProblem(OriginDenial.DUPLICATE, f"seq 重复：{repeated}（去重后再提交）")
        )

    index = {event.seq: event for event in events}
    turns, unsure = _walk_turns(events)

    missing = sorted({seq for seq in accepted if seq not in index})
    if missing:
        problems.append(
            OriginProblem(
                OriginDenial.SEQ_MISSING,
                f"这些 seq 在目标会话里不存在：{missing}（可能属于别的会话，或日志被截断）",
            )
        )

    # 只看真的存在的那几条：不存在的事件谈类型与轮次没有意义，报两条错只会混淆。
    present = [seq for seq in accepted if seq in index]
    wrong_type = sorted(seq for seq in present if index[seq].type not in ORIGIN_EVENT_TYPES)
    if wrong_type:
        described = ", ".join(f"{seq}={index[seq].type}" for seq in wrong_type)
        problems.append(
            OriginProblem(
                OriginDenial.EVENT_TYPE,
                f"这些事件类型不能作为经验证据：{described}",
            )
        )

    # 轮次定不下来的证据一律拒。**在窗口之前**判：一个猜出来的轮次进窗口只是
    # 换了个方式让它过——窗口放宽的是"允许往回几轮"，不是"允许不知道是第几轮"。
    guessed = sorted(seq for seq in present if seq in unsure)
    if guessed:
        problems.append(
            OriginProblem(
                OriginDenial.TURN_UNCERTAIN,
                f"这些 seq 属于哪一轮无法唯一确定：{guessed}"
                "（结果的事件载荷坏了，或它回答的那次调用不在日志里；按位置推断不作数）",
            )
        )

    # 能定性归属的那几条才谈窗口。定不下来的已经报过，再按猜的轮次判一次只会多一条噪声。
    attributed = [seq for seq in present if seq not in unsure]
    span = max(0, span)
    if turn is not None:
        low, high = turn - span, turn
        off = sorted(seq for seq in attributed if not (low <= turns[seq] <= high))
        if off:
            if span == 0:
                detail = f"这些 seq 不属于第 {turn} 轮：{off}"
            else:
                detail = (
                    f"这些 seq 不在第 {turn} 轮可回看的 {span} 轮内"
                    f"（只允许第 {low}..{high} 轮）：{off}"
                )
            problems.append(OriginProblem(OriginDenial.TURN_MISMATCH, detail))
        # 锚点：断言了轮次，就必须至少有一条证据真的落在那一轮。少了这条，把一整组
        # 证据往前挪一轮也能过窗口——而 `Origin.turn` 会指向一件这些证据谁都不在其中
        # 的事。`attributed` 为空说明已经报过"不存在"或"定不下来"，不在这里追加噪声。
        elif attributed and not any(turns[seq] == turn for seq in attributed):
            problems.append(
                OriginProblem(
                    OriginDenial.TURN_MISMATCH,
                    f"没有任何一条证据属于第 {turn} 轮：这条经历的轮次对不上被引用的事件",
                )
            )
    if problems:
        raise OriginRejected(problems)

    resolved_turn = turn
    if resolved_turn is None:
        # 没断言轮次：所有证据同属一轮时把它记下来（更精确），跨轮时留空。
        # 留空比猜一个更诚实——`Origin.turn` 只有一个格子，装不下两轮。
        distinct = {turns[seq] for seq in accepted}
        resolved_turn = next(iter(distinct)) if len(distinct) == 1 else None

    evidence = tuple(
        OriginEvidence(seq=seq, turn=turns[seq], event_type=index[seq].type)
        for seq in sorted(accepted)
    )
    return VerifiedOrigin(
        origin=Origin(session_id=session_id, seqs=tuple(sorted(accepted)), turn=resolved_turn),
        evidence=evidence,
    )


# ------------------------------------------------------------------ 读取与定位


async def verify_origin_in(
    reader: SessionReader,
    *,
    session_id: str,
    seqs: Sequence[int],
    turn: int | None,
    scope: OriginScope = "self",
    span: int = 0,
) -> VerifiedOrigin:
    """决定去哪份日志里找 seqs，然后交给 `verify_origin`。

    `scope="parent"` 时目标会话**只**来自 `SessionMeta.parent_session`——服务端在
    创建子会话时写的那个字段。调用方无法指定，于是"子会话声称自己有个更权威的父会话"
    这件事在接口上就表达不出来。

    `span` 原样透传：去哪份日志找，与"那组证据允许多宽"是两件事，不要在这里合成一个
    参数——否则"父会话"与"跨轮"会变成同一种放宽，而它们该各自受控。
    """
    meta = await _read_meta(reader, session_id)
    if scope == "parent":
        parent = meta.parent_session
        if not parent:
            raise OriginRejected(
                [
                    OriginProblem(
                        OriginDenial.PARENT_UNKNOWN,
                        "当前会话没有父会话：不能引用任何其他会话的事件",
                    )
                ]
            )
        # 父会话必须真实存在。`read_meta` 找不到就抛，这里不猜。
        await _read_meta(reader, parent)
        target = parent
    else:
        target = session_id

    events = await _read_events(reader, target)
    return verify_origin(events, session_id=target, seqs=seqs, turn=turn, span=span)


def build_origin_verifier(
    reader: SessionReader,
    *,
    scope: OriginScope = "self",
    fixed_turn: int | None = None,
    span: int = 0,
) -> OriginVerifier:
    """装配用的工厂：把 `reader`、`scope` 与（可选的）固定轮次闭进一个回调。

    回调签名与 `build_memory_tools(verify_origin=...)` 的协议一致，返回**已经构造好的**
    `Origin`——记忆层拿到的就是可以直接落盘的东西，它无从判断也不需要判断来源真假。

    `fixed_turn` / `span` 只给**后台提炼子会话**用。它的 `ToolContext.turn` 是它自己的
    第 1 轮，与被引用的父会话轮次毫无关系；拿它去核对父会话日志，结果是"每一组证据都
    不在第 1 轮"，一条也写不进来——安全，但整条链路等于没接。所以那个装配点把轮次
    换成 Digest 给的轮次（同样来自真实事件，不是模型填的），窗口按信号种类给
    （`origin_turn_span`）。

    主对话的 `experience_write` 由装配层传 `span=1`（见 `MAIN_SESSION_ORIGIN_SPAN`）：
    允许引用上一轮事件，但 `verify_origin` 的锚点仍要求至少一条证据落在当前轮，
    跨会话引用依旧被拒。子会话的窗口仍由各自的 `fixed_turn`/`span` 决定。
    """

    async def verify(
        *, session_id: str, seqs: tuple[int, ...], turn: int | None
    ) -> tuple[Origin, ...]:
        result = await verify_origin_in(
            reader,
            session_id=session_id,
            seqs=seqs,
            turn=turn if fixed_turn is None else fixed_turn,
            scope=scope,
            span=span,
        )
        return (result.origin,)

    return verify


# ------------------------------------------------------------------ 与 Digest 的接口


def origin_seqs_from_digest(digest: ExperienceDigest) -> tuple[int, ...]:
    """一条 Digest 实际用到的全部事件 seq。**这是 Digest 到 Origin 的唯一映射。**

    取的是"被引用进材料的事件"，而不是 `evidence_seqs` 的原样复制：

    - `tools`：`call_seq` 与 `result_seq` **都要**。只带上调用、丢下结果，就等于让
      "它到底成没成"失去出处——而这恰恰是经历里最需要复核的一句。
    - `plan` / `rejection` / `corrections`：它们各自都来自真实事件，一样要能追溯。
    - `gaps` 里 `missing` 与 `not_citable` 的 seq 一律剔除：前者根本不存在，
      后者是派生文本。`no_result` / `corrupt` 的 seq 要**保留**——那次调用真实发生过，
      只是结果不可用，而材料里确实引用了这次调用。
    - `omitted` 是"有但没抄进材料"的，不得自动加入：来源要严格等于引用。
    - `foreign` 结构上就不进这里：它连 seq 字段的类型都不一样（别人的 seq 不属于本会话）。

    输出升序去重，与 `Origin.seqs` 的规范化形态一致。
    """
    blocked = {gap.seq for gap in digest.gaps if gap.reason in ("missing", "not_citable")} | set(
        digest.omitted
    )

    collected: set[int] = set()
    for item in digest.tools:
        collected.add(item.call_seq)
        if item.result_seq is not None:
            collected.add(item.result_seq)
    if digest.plan is not None:
        collected.add(digest.plan.seq)
    if digest.rejection is not None:
        collected.update(digest.rejection.seqs)
        collected.add(digest.rejection.call_seq)
    for utterance in digest.corrections:
        collected.add(utterance.seq)
    return tuple(sorted(collected - blocked))


async def verify_digest_origin(
    digest: ExperienceDigest,
    reader: SessionReader,
    *,
    session_id: str,
    scope: OriginScope = "self",
    span: int | None = None,
) -> VerifiedOrigin:
    """按 Digest 收集 seq，再逐条核对它们的真实轮次。

    `turn` 取 Digest 自己那一个（它来自信号，而信号来自真实事件），窗口按 `kind` 取：
    `failure_then_success` 允许回看 `LOOKBACK_TURNS` 轮，其余三种严格单轮。**不给
    所有信号统一开窗口**，否则"轮次"这个约束会退化成"大概其在这一段"。

    `span` 只在需要偏离那张表时显式传（例如 E1-4 若调宽了 `detect_signals` 的回看
    宽度，就得同步告诉这里）。不传＝按表推。对齐不了的后果是**拒绝**而不是放行，
    方向是安全的：宁可少记一条经验，不可让一条轮次说不清的经验落盘。
    """
    window = origin_turn_span(digest.kind) if span is None else span
    return await verify_origin_in(
        reader,
        session_id=session_id,
        seqs=origin_seqs_from_digest(digest),
        turn=digest.turn,
        scope=scope,
        span=window,
    )


# ------------------------------------------------------------------ 小工具


async def _read_meta(reader: SessionReader, session_id: str) -> SessionMeta:
    try:
        return await reader.read_meta(SessionId(session_id))
    except SessionError as exc:
        raise _denied_from(exc) from None


async def _read_events(reader: SessionReader, session_id: str) -> Sequence[SessionEvent]:
    try:
        return await reader.load(SessionId(session_id))
    except SessionError as exc:
        raise _denied_from(exc) from None


def _denied_from(exc: SessionError) -> OriginRejected:
    """把会话层的错误翻成"来源不成立"。

    消息里**不带** session id、不带文件路径：拒绝的理由只需要说明"读不到"，把路径写进
    错误文本等于让一条工具结果泄漏本机目录结构。真正要查的场合看日志。
    """
    if exc.code is ErrorCode.SESSION_NOT_FOUND:
        return OriginRejected([OriginProblem(OriginDenial.SESSION_UNKNOWN, "目标会话不存在")])
    return OriginRejected(
        [OriginProblem(OriginDenial.SESSION_UNREADABLE, "目标会话的日志无法读取（可能已损坏）")]
    )


__all__ = [
    "ORIGIN_EVENT_TYPES",
    "ORIGIN_EXCLUDED_TYPES",
    "ORIGIN_TURN_SPAN",
    "OriginDenial",
    "OriginEvidence",
    "OriginProblem",
    "OriginRejected",
    "OriginScope",
    "SessionReader",
    "VerifiedOrigin",
    "build_origin_verifier",
    "origin_seqs_from_digest",
    "origin_turn_span",
    "seq_turns",
    "uncertain_seqs",
    "verify_digest_origin",
    "verify_origin",
    "verify_origin_in",
]
