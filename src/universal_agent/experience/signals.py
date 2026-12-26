"""经验信号：从会话事件里挑出"值得总结的那几段"，但不负责总结。

## 为什么单独一层

`store.py` 负责记忆的存储与生命周期；信号检测回答的是另一个问题——"这段历史里
有没有东西值得写下来"。两者的输入不同（一个吃记录，一个吃事件）、失败模式也不同
（写坏了记忆会污染上下文，检测错了只是多一次白跑）。合成一处，`store.py` 就会
开始 import 会话层，而那是分层里明令禁止的方向。

所以这里只做三件事：读事件、认出模式、吐出一组 seq。**不写盘、不调模型、不碰
MemoryStore、不生成一句自然语言结论**。真正的措辞交给提炼子代理，它才有资格判断
"这条经验说不说得清"。

## 信号是"证据指针"，不是结论

`evidence` 里的每个 seq 都指向**当前会话**的一段真实事件，并且会被直接写进
`ExperienceMeta.origin`。这条约束不能松：`Origin` 的后缀是"能被服务端复核的出处"，
一旦把别的会话的 seq 混进来，复核就会失败，或者更糟——复核通过但指向无关的事。
跨会话重复失败因此只带"指纹 + 错误头 + 次数"，**不带对方的正文，也不带对方的 seq**。

## 两个键的分工

- `failure_then_success` 用**调用身份**匹配：成功那一次没有 error code，
  拿失败指纹去找它永远找不到。
- `repeat_failure` 用**失败指纹**：同名工具参数不同是常态，只有"同一动作 + 同一
  错误"才配叫同一个坑。

两个键都来自 `kernel/fingerprint.py`，与漂移检测共用同一份归一化规则。

## 只做确定能做的事

文本纠正（"不对，应该……"）**不足以单独成为信号**：否定词出现在正常请求里太常见，
"帮我改一下"也能匹配。所以它只能作为辅助证据挂到别的信号上（`correction_seqs`），
永远不单独触发提炼。用户"拒绝并说明理由"是例外——那是用户亲手点的否，还写了原因，
没有推断成分。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from universal_agent.kernel.errors import SessionError
from universal_agent.kernel.fingerprint import (
    call_identity,
    canonical_json,
    error_head,
    failure_key,
    short_id,
)
from universal_agent.model.types import ToolResultMessage
from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
    int_field,
)

# 往回看几轮。失败与成功的配对允许跨轮（第 3 轮踩坑、第 4 轮改好），但太远的
# "成功"已经与那次失败无关了——中间用户可能换了整个话题。
LOOKBACK_TURNS = 3

# procedure 的下限。三个数一起挡的是"每轮都像流程"这种噪声：
# 只做了一次读文件、两个工具调用的轮次，不构成值得复用的流程。
PROCEDURE_MIN_ITEMS = 3
PROCEDURE_MIN_CALLS = 5
PROCEDURE_MIN_TOOLS = 2

# 辅助证据用的否定标记。**只加证据、不触发提炼**，所以宁可比需要的宽一点：
# 多带一句无关的话，代价是提炼时多读两行；漏掉真正的那句纠正，代价是这次经验
# 少了最关键的一句人话。
_CORRECTION_MARKERS: tuple[str, ...] = (
    "不对",
    "我是说",
    "错了",
    "不是这样",
    "别用",
    "不要用",
    "应该",
    "重新",
)


class SignalKind(StrEnum):
    FAILURE_THEN_SUCCESS = "failure_then_success"
    REJECTED_WITH_REASON = "rejected_with_reason"
    REPEAT_FAILURE = "repeat_failure"
    PROCEDURE_COMPLETED = "procedure_completed"


# 一轮里同时命中多个信号时，只留一个。顺序不是"重要性"排序，而是**证据强度**：
# 用户拒绝排第一，因为那是唯一一个"证据就是用户原话"的信号，零推断；
# 流程排最后，因为它最容易在平淡的正常工作里误报。
_PRIORITY: dict[SignalKind, int] = {
    SignalKind.REJECTED_WITH_REASON: 0,
    SignalKind.FAILURE_THEN_SUCCESS: 1,
    SignalKind.REPEAT_FAILURE: 2,
    SignalKind.PROCEDURE_COMPLETED: 3,
}


@dataclass(frozen=True, slots=True)
class ToolAttempt:
    """一次工具调用及其结果。

    `result_seq is None` 表示"调了但没等到结果"（被取消、进程被杀）。它与
    `is_error=True` 是两件事：前者不知道成没成，后者明确失败。混成一个字段会让
    "未知"被当成"失败"，进而拿它去配对成功，凭空造出一条经验。
    """

    call_id: str
    call_seq: int
    result_seq: int | None
    name: str
    turn: int
    step: int
    # 实际执行参数（`tools/pre-execute` 改写后的那份）。比对与展示都用它。
    arguments: dict[str, object] = field(default_factory=dict, compare=False, hash=False)
    is_error: bool = False
    code: str | None = None
    # 调用身份：工具名 + 参数。同一个动作的唯一依据。
    identity: str = ""
    # 错误正文的归一化头。只在失败时有值。
    error_head: str = ""
    # 失败指纹：调用身份 + code + 错误头。同一个坑的唯一依据。
    failure_key: str | None = None

    @property
    def finished(self) -> bool:
        return self.result_seq is not None


@dataclass(frozen=True, slots=True)
class PlanSnapshot:
    """一次计划的全量快照（`todo/update` 是全量而非增量）。"""

    update_seq: int
    turn: int
    step: int
    items: tuple[tuple[str, str], ...]

    @property
    def total(self) -> int:
        return len(self.items)

    @property
    def completed(self) -> int:
        return sum(1 for _, status in self.items if status == "completed")

    @property
    def all_completed(self) -> bool:
        return bool(self.items) and self.completed == self.total


@dataclass(frozen=True, slots=True)
class ForeignFailure:
    """别的会话里出现过同一个失败指纹。

    **只有计数与错误头**：跨会话扫描的产物，不允许携带对方正文。带正文就等于
    "经验"成了会话内容的搬运通道，而用户从没同意过这件事。
    `seq` 只用于日志，不进入 `evidence`——它不属于当前会话。
    """

    session_id: str
    count: int
    error_head: str
    seq: int


@dataclass(frozen=True, slots=True)
class ExperienceSignal:
    """一条"值得看看"的定位结果。seq 可直接写进 `Origin.seqs`。"""

    kind: SignalKind
    turn: int
    # 12 位稳定短 ID。同一个信号在若干轮内不重复触发提炼，靠的就是它。
    fingerprint: str
    # 升序去重的 seq，全部属于当前会话。
    evidence: tuple[int, ...]
    # 给日志与测试读的一句话。**不是给模型的 prompt**，措辞随实现变。
    headline: str
    failure: ToolAttempt | None = None
    success: ToolAttempt | None = None
    plan: PlanSnapshot | None = None
    # 被用户拒绝的那次调用（rejected_with_reason）。
    rejected: ToolAttempt | None = None
    approval_seqs: tuple[int, ...] = ()
    rejection_note: str | None = None
    # 跨会话重复失败的证据（只有计数与错误头，没有对方 seq）。
    foreign: tuple[ForeignFailure, ...] = ()
    # 本轮的辅助证据：用户可能说过一句纠正的话。永不单独触发。
    correction_seqs: tuple[int, ...] = ()
    tools_used: tuple[str, ...] = ()
    steps: int = 0


# ------------------------------------------------------------------ 解析


def arguments_dict(raw: object) -> dict[str, object]:
    """把事件里的参数对象收成 `dict[str, object]`。

    事件 `data` 的值是 `JsonValue` 联合类型，直接 `dict(raw)` 推断出来的是
    `dict[str, JsonValue]`；`ToolAttempt.arguments` 要的是 `dict[str, object]`，
    字典值类型不变，两者不能直接互赋。逐项搬一遍即可，不丢字段。
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, object] = {}
    for key, value in raw.items():
        out[str(key)] = value
    return out


def extract_attempts(events: Sequence[SessionEvent]) -> tuple[ToolAttempt, ...]:
    """把 `tool/call` 与 `tool/result` 配对成调用记录。

    配对键是 `tool_call_id`，而它在两边**不在同一个位置**：`tool/call` 在
    `data` 里，`tool/result` 在消息载荷里（`ToolResultMessage`）。去 `data` 上找
    它只会静默拿到 `None`，然后把所有结果算成"无主"——一个不报错的错。

    坏事件（缺字段、载荷校验不过）直接跳过，不让一条脏数据废掉整轮检测：
    检测是尽力而为的派生视图，不是事实来源。
    """

    pending: dict[str, tuple[int, str, dict[str, object], int, int]] = {}
    out: list[ToolAttempt] = []

    for event in events:
        if event.type is SessionEventType.TOOL_CALL:
            call_id = event.data.get("tool_call_id")
            name = event.data.get("name")
            if not isinstance(call_id, str) or not isinstance(name, str):
                continue
            raw = event.data.get("arguments")
            arguments = arguments_dict(raw)
            pending[call_id] = (
                event.seq,
                name,
                arguments,
                int_field(event.data, "turn"),
                int_field(event.data, "step"),
            )
            continue

        if event.type is not SessionEventType.TOOL_RESULT:
            continue

        message = _tool_result_message(event)
        if message is None:
            continue
        call = pending.pop(message.tool_call_id, None)
        if call is None:
            # 有结果没调用：日志被截断过，或者这是另一段历史的尾巴。
            # 编一个调用出来只会让它参与配对，所以直接不认。
            continue
        call_seq, name, call_args, turn, step = call
        rewritten = event.data.get("arguments")
        arguments = arguments_dict(rewritten) if isinstance(rewritten, dict) else call_args
        code = event.tool_result_code()
        head = error_head(message.text) if message.is_error else ""
        out.append(
            ToolAttempt(
                call_id=message.tool_call_id,
                call_seq=call_seq,
                result_seq=event.seq,
                name=name,
                turn=turn,
                step=step,
                arguments=arguments,
                is_error=message.is_error,
                code=code,
                identity=call_identity(name, arguments),
                error_head=head,
                failure_key=(
                    failure_key(name, arguments, code=code, message=message.text)
                    if message.is_error
                    else None
                ),
            )
        )

    return tuple(out)


def plan_snapshots(events: Sequence[SessionEvent]) -> tuple[PlanSnapshot, ...]:
    """按事件顺序取出所有计划快照。坏载荷跳过。"""
    out: list[PlanSnapshot] = []
    for event in events:
        if event.type is not SessionEventType.TODO_UPDATE:
            continue
        raw = event.data.get("todos")
        if not isinstance(raw, list):
            continue
        items: list[tuple[str, str]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            status = item.get("status")
            if not isinstance(content, str) or not content.strip():
                continue
            items.append((content, status if isinstance(status, str) else "pending"))
        if not items:
            continue
        out.append(
            PlanSnapshot(
                update_seq=event.seq,
                turn=int_field(event.data, "turn"),
                step=int_field(event.data, "step"),
                items=tuple(items),
            )
        )
    return tuple(out)


def _tool_result_message(event: SessionEvent) -> ToolResultMessage | None:
    try:
        message = event.message()
    except SessionError:
        return None
    return message if isinstance(message, ToolResultMessage) else None


def _seq_turns(events: Sequence[SessionEvent]) -> dict[int, int]:
    """seq -> 所属 turn。

    用户消息的载荷里**没有 turn 字段**（`user_message()` 只写了 message），
    所以它属于哪一轮只能靠位置推：落在哪两个 `turn/start` 之间就是哪一轮。
    靠文本猜不可行——同一句话可能出现在任意两轮里。
    """
    turns: dict[int, int] = {}
    current = 0
    for event in events:
        if event.type is SessionEventType.TURN_START:
            current = int_field(event.data, "turn", current)
        turns[event.seq] = current
    return turns


def _correction_seqs(events: Sequence[SessionEvent], turn: int) -> tuple[int, ...]:
    """本轮里像"纠正"的用户消息 seq。**只作辅助证据**。"""
    seq_turn = _seq_turns(events)
    found: list[int] = []
    for event in events:
        if event.type is not SessionEventType.USER_MESSAGE:
            continue
        if seq_turn.get(event.seq) != turn:
            continue
        message = user_text(event)
        if message is None:
            continue
        if any(marker in message for marker in _CORRECTION_MARKERS):
            found.append(event.seq)
    return tuple(found)


def user_text(event: SessionEvent) -> str | None:
    """用户消息里的纯文本；载荷不可解析或没有文本时返回 None。

    `digest.py` 与本模块共用这一份实现：两处对"这条用户消息说了什么"的判定
    必须一致，否则同一事件在检测阶段与整理阶段会得到不同的结论。
    """
    raw = event.data.get("message")
    if not isinstance(raw, dict):
        return None
    content = raw.get("content")
    if not isinstance(content, list):
        return None
    parts = [
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    text = "".join(parts).strip()
    return text or None


# 兼容别名：旧调用方 / 测试可能仍按私有名引用。
_user_text = user_text


# ------------------------------------------------------------------ 检测


def detect_signals(
    events: Sequence[SessionEvent],
    *,
    turn: int,
    foreign_failures: Mapping[str, Sequence[ForeignFailure]] | None = None,
    lookback_turns: int = LOOKBACK_TURNS,
    max_signals: int = 1,
) -> tuple[ExperienceSignal, ...]:
    """本轮有哪些信号？

    `max_signals` 默认 1：一轮任务同时"踩坑又成功"和"顺手做完一个流程"时，
    两条都提炼等于一次任务换两条记忆。噪声的代价不是存储，是用户开始不信。
    """
    attempts = extract_attempts(events)
    if not attempts:
        return ()
    recent = tuple(attempt for attempt in attempts if turn - lookback_turns <= attempt.turn <= turn)
    if not recent:
        return ()

    corrections = _correction_seqs(events, turn)
    found: list[ExperienceSignal] = []
    found.extend(_failure_then_success(recent, turn=turn, corrections=corrections))
    found.extend(_rejected_with_reason(events, recent, turn=turn, corrections=corrections))
    found.extend(
        _repeat_failure(recent, foreign_failures or {}, turn=turn, corrections=corrections)
    )
    procedure = _procedure_completed(events, recent, turn=turn, corrections=corrections)
    if procedure is not None:
        found.append(procedure)
    return _pick(found, max_signals)


def _pick(found: Sequence[ExperienceSignal], max_signals: int) -> tuple[ExperienceSignal, ...]:
    """同种同指纹去重，再按证据强度排序取前 N 条。"""
    unique: dict[tuple[SignalKind, str], ExperienceSignal] = {}
    for signal in found:
        unique.setdefault((signal.kind, signal.fingerprint), signal)
    ordered = sorted(
        unique.values(),
        key=lambda signal: (
            _PRIORITY[signal.kind],
            -len(signal.evidence),
            signal.evidence[0] if signal.evidence else 0,
        ),
    )
    return tuple(ordered[: max(0, max_signals)])


def _failure_then_success(
    attempts: Sequence[ToolAttempt], *, turn: int, corrections: tuple[int, ...]
) -> list[ExperienceSignal]:
    """同一个调用先失败、后成功。

    配对用**调用身份**而不是失败指纹：成功那一次根本没有 error code。
    参数必须一模一样，所以这条信号讲的是"同一件事重来一次就成了"——它指向的是
    环境（锁、服务没起、权限没给、网络抖），不是"换了个做法"。换做法那一类
    在 E1 里识别不了（同名工具、参数不同，无法判断是否同一件事，`shell` 尤其如此），
    这是已知缺口，记在交接里，不要在这里用模糊匹配去补。
    """
    pending: dict[str, ToolAttempt] = {}
    out: list[ExperienceSignal] = []
    for attempt in attempts:
        if not attempt.finished:
            # 这次调用没等到结果，"上一个失败"不再是最后状态了。
            pending.pop(attempt.identity, None)
            continue
        if attempt.is_error:
            pending[attempt.identity] = attempt
            continue
        failed = pending.pop(attempt.identity, None)
        if failed is None or attempt.turn != turn:
            continue
        evidence = _merge(
            (failed.call_seq, failed.result_seq, attempt.call_seq, attempt.result_seq),
            corrections,
        )
        out.append(
            ExperienceSignal(
                kind=SignalKind.FAILURE_THEN_SUCCESS,
                turn=turn,
                fingerprint=short_id(failed.failure_key or failed.identity),
                evidence=evidence,
                headline=(
                    f"`{attempt.name}` 以同一调用失败一次后重试成功"
                    f"（seq {failed.call_seq} → {attempt.call_seq}）"
                ),
                failure=failed,
                success=attempt,
                correction_seqs=corrections,
            )
        )
    return out


def _rejected_with_reason(
    events: Sequence[SessionEvent],
    attempts: Sequence[ToolAttempt],
    *,
    turn: int,
    corrections: tuple[int, ...],
) -> list[ExperienceSignal]:
    """用户拒绝了某个操作，并写了理由。

    这是最强的一条：证据就是用户的原话，没有推断。所以它不需要凑阈值，
    只要 `approved=false` 且 `note` 非空就成立。
    """
    by_call = {attempt.call_id: attempt for attempt in attempts}
    asked: dict[str, int] = {}
    out: list[ExperienceSignal] = []

    for event in events:
        if event.type is SessionEventType.APPROVAL_ASKED:
            call_id = event.data.get("tool_call_id")
            if isinstance(call_id, str):
                asked[call_id] = event.seq
            continue
        if event.type is not SessionEventType.APPROVAL_DECIDED:
            continue
        if event.data.get("approved") is not False:
            continue
        note = event.data.get("note")
        if not isinstance(note, str) or not note.strip():
            continue
        call_id = event.data.get("tool_call_id")
        if not isinstance(call_id, str):
            continue
        rejected = by_call.get(call_id)
        if rejected is None or rejected.turn != turn:
            continue
        approval = (asked[call_id], event.seq) if call_id in asked else (event.seq,)
        evidence = _merge((*approval, rejected.call_seq, rejected.result_seq), corrections)
        out.append(
            ExperienceSignal(
                kind=SignalKind.REJECTED_WITH_REASON,
                turn=turn,
                fingerprint=short_id(f"{rejected.identity}\x1f{error_head(note)}"),
                evidence=evidence,
                headline=f"用户拒绝 `{rejected.name}` 并说明原因：{note.strip()[:60]}",
                rejected=rejected,
                approval_seqs=approval,
                rejection_note=note.strip(),
                correction_seqs=corrections,
            )
        )
    return out


def _repeat_failure(
    attempts: Sequence[ToolAttempt],
    foreign: Mapping[str, Sequence[ForeignFailure]],
    *,
    turn: int,
    corrections: tuple[int, ...],
) -> list[ExperienceSignal]:
    """同一个失败在本轮再次出现，且别的会话里也踩过。

    `evidence` 里**只有当前会话的 seq**。对方的 session id、次数、错误头放在
    `foreign` 里只用于展示与判断；把对方的 seq 混进证据，`Origin` 复核会失败，
    或者更糟——复核通过但指向无关的事。
    """
    out: list[ExperienceSignal] = []
    for attempt in attempts:
        if attempt.turn != turn or not attempt.is_error or not attempt.failure_key:
            continue
        hits = tuple(foreign.get(attempt.failure_key, ()))
        if not hits:
            continue
        evidence = _merge((attempt.call_seq, attempt.result_seq), corrections)
        total = sum(hit.count for hit in hits)
        out.append(
            ExperienceSignal(
                kind=SignalKind.REPEAT_FAILURE,
                turn=turn,
                fingerprint=short_id(attempt.failure_key),
                evidence=evidence,
                headline=(
                    f"`{attempt.name}` 的这个失败在另外 {len(hits)} 个会话里出现过，合计 {total} 次"
                ),
                failure=attempt,
                foreign=hits,
                correction_seqs=corrections,
            )
        )
    return out


def _procedure_completed(
    events: Sequence[SessionEvent],
    attempts: Sequence[ToolAttempt],
    *,
    turn: int,
    corrections: tuple[int, ...],
) -> ExperienceSignal | None:
    """一轮里既有完整计划、又有多步工具调用、且全部收尾干净。

    三个"没有"是刻意留的：不要求模型在计划里写得多好、不要求工具种类有代表性、
    不判断这套流程新颖与否——那都是提炼子代理该下的判断。这里只负责确认
    "有一条走通了的、有形状的路"，走不走得通是否值得记，不归检测管。
    """
    if _turn_end_reason(events, turn) != "completed":
        return None
    plan = _last_plan(events, turn)
    if plan is None or not plan.all_completed or plan.total < PROCEDURE_MIN_ITEMS:
        return None

    in_turn = tuple(attempt for attempt in attempts if attempt.turn == turn)
    identities = {attempt.identity for attempt in in_turn}
    names = {attempt.name for attempt in in_turn}
    if len(identities) < PROCEDURE_MIN_CALLS or len(names) < PROCEDURE_MIN_TOOLS:
        return None

    # 每一步的最后一次尝试都必须是成功的。留着未收尾的失败，等于把"半途而废"
    # 当成"验证过的流程"记下来——那比不记更糟。
    last: dict[str, ToolAttempt] = {}
    for attempt in in_turn:
        last[attempt.identity] = attempt
    if any(attempt.is_error or not attempt.finished for attempt in last.values()):
        return None

    seqs: list[int] = [plan.update_seq]
    for attempt in in_turn:
        seqs.append(attempt.call_seq)
        # `result_seq is None` 表示这次调用没等到结果：它没有可引用的证据位置，
        # 不能把 None 混进 seq 列表（后续排序会炸，且 Origin 不允许非整数）。
        if attempt.result_seq is not None:
            seqs.append(attempt.result_seq)
    evidence = _merge(tuple(seqs), corrections)
    steps = max((attempt.step for attempt in in_turn), default=0) + 1
    return ExperienceSignal(
        kind=SignalKind.PROCEDURE_COMPLETED,
        turn=turn,
        fingerprint=short_id(
            canonical_json({"plan": [list(item) for item in plan.items], "tools": sorted(names)})
        ),
        evidence=evidence,
        headline=(
            f"{plan.completed}/{plan.total} 项计划全部完成，"
            f"用了 {len(identities)} 次调用 / {len(names)} 种工具"
        ),
        plan=plan,
        correction_seqs=corrections,
        tools_used=tuple(sorted(names)),
        steps=steps,
    )


def _turn_end_reason(events: Sequence[SessionEvent], turn: int) -> str | None:
    for event in reversed(events):
        if event.type is not SessionEventType.TURN_END:
            continue
        if int_field(event.data, "turn") != turn:
            continue
        reason = event.data.get("reason")
        return reason if isinstance(reason, str) else None
    return None


def _last_plan(events: Sequence[SessionEvent], turn: int) -> PlanSnapshot | None:
    for snapshot in reversed(plan_snapshots(events)):
        if snapshot.turn == turn:
            return snapshot
    return None


def _merge(seqs: Sequence[int | None], extra: Sequence[int]) -> tuple[int, ...]:
    """null 剔除、去重、升序。`evidence` 是要写进 `Origin.seqs` 的，顺序即读日志的顺序。"""
    values = {seq for seq in seqs if isinstance(seq, int)}
    values.update(extra)
    return tuple(sorted(values))


__all__ = [
    "LOOKBACK_TURNS",
    "PROCEDURE_MIN_CALLS",
    "PROCEDURE_MIN_ITEMS",
    "PROCEDURE_MIN_TOOLS",
    "ExperienceSignal",
    "ForeignFailure",
    "PlanSnapshot",
    "SignalKind",
    "ToolAttempt",
    "arguments_dict",
    "detect_signals",
    "extract_attempts",
    "plan_snapshots",
    "user_text",
]
