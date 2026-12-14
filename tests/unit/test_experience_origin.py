"""来源校验（Origin）的契约测试。

`origin.py` 的存在理由只有一句：**模型可以提出候选，但不能自己决定"出处是什么"。**
围绕这句，这里测四类会悄悄坏掉的事：

1. **不许只验一半**。`tool/call` 与 `tool/result` 是一对：只验调用、丢下结果，就等于
   让"它到底成没成"失去出处；而"静默过滤掉非法的几条、留下合法的"会让一条被削过的
   来源看起来完整。
2. **不许换一个会话**。别人的 seq 在当前会话的日志里找不到，所以"引用其他会话"在
   结构上就过不去；`foreign` 只带计数，不带 seq。
3. **不许拿注解当证据**。`compaction` / `context/trimmed` 是系统对历史的摘要，
   `assistant/message` 是模型自己的话——拿它们当证据是循环论证。
4. **不许漏掉新类型**。事件类型是闭集，白名单与排除表必须**穷尽**：新增一种类型时
   必须做一次判断，而不是默认继承"可以当证据"。
5. **不许把"跨轮"当成"不用管轮次"**。`failure_then_success` 的证据本来横跨两轮，
   所以窗口只能是显式参数（`span`），且宽度按信号给、锚点必须被兑现。放宽轮次与取消
   轮次之间只差一点，这一点就是"这条经历到底属于哪一轮"还成不成立。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from universal_agent.agent.context.experience.digest import (
    CITABLE_EVENT_TYPES,
    DigestGap,
    ExperienceDigest,
    PlanEvidence,
    RejectionEvidence,
    ToolEvidence,
    Utterance,
    build_digest,
)
from universal_agent.agent.context.experience.origin import (
    ORIGIN_EVENT_TYPES,
    ORIGIN_EXCLUDED_TYPES,
    OriginDenial,
    OriginRejected,
    origin_seqs_from_digest,
    origin_turn_span,
    seq_turns,
    uncertain_seqs,
    verify_digest_origin,
    verify_origin,
)
from universal_agent.agent.context.experience.signals import (
    LOOKBACK_TURNS,
    ForeignFailure,
    SignalKind,
    detect_signals,
)
from universal_agent.agent.context.memory.providers.store import Origin
from universal_agent.agent.context.session.events import (
    SessionEvent,
    SessionEventType,
    message_payload,
)
from universal_agent.agent.context.session.store import SessionMeta
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    TextBlock,
    ToolResultMessage,
    UserMessage,
)

TS = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


# ------------------------------------------------------------------ 构造


def _event(seq: int, kind: SessionEventType, **data: object) -> SessionEvent:
    return SessionEvent(seq=seq, ts=TS, type=kind, data=dict(data))


def _turn_start(seq: int, turn: int) -> SessionEvent:
    return _event(seq, SessionEventType.TURN_START, turn=turn, permission="allow")


def _turn_end(seq: int, turn: int, reason: str = "completed") -> SessionEvent:
    return _event(seq, SessionEventType.TURN_END, turn=turn, reason=reason)


def _call(seq: int, call_id: str, *, turn: int = 1, name: str = "shell") -> SessionEvent:
    return _event(
        seq,
        SessionEventType.TOOL_CALL,
        tool_call_id=call_id,
        name=name,
        arguments={"command": "ls"},
        turn=turn,
        step=0,
    )


def _result(seq: int, call_id: str, text: str = "ok", *, error: bool = False) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.TOOL_RESULT,
        message=message_payload(
            ToolResultMessage(tool_call_id=call_id, content=[TextBlock(text=text)], is_error=error)
        ),
        code="TOOL_FAILED" if error else None,
    )


def _user(seq: int, text: str) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.USER_MESSAGE,
        message=message_payload(UserMessage(content=[TextBlock(text=text)])),
    )


def _todo(seq: int, turn: int, items: list[tuple[str, str]]) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.TODO_UPDATE,
        todos=[{"content": c, "status": s} for c, s in items],
        turn=turn,
        step=0,
    )


def _asked(seq: int, call_id: str) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.APPROVAL_ASKED,
        tool_call_id=call_id,
        tool="shell",
        danger="write",
        reason="needs approval",
        arguments={},
    )


def _decided(seq: int, call_id: str, *, approved: bool, note: str | None = None) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.APPROVAL_DECIDED,
        tool_call_id=call_id,
        approved=approved,
        note=note,
    )


def _compaction(seq: int) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.COMPACTION,
        message=message_payload(AssistantMessage(content=[TextBlock(text="摘要")])),
        start_seq=0,
        end_seq=0,
        before_chars=10,
        after_chars=5,
    )


def _session() -> list[SessionEvent]:
    """一轮完整的执行：计划 → 两次调用 → 用户拒绝一次 → 一个派生文本。"""
    return [
        _turn_start(0, 1),
        _todo(1, 1, [("读配置", "completed"), ("跑测试", "completed")]),
        _call(2, "c1"),
        _result(3, "c1", "3 passed"),
        _call(4, "c2"),
        _asked(5, "c2"),
        _decided(6, "c2", approved=False, note="不要动生产库"),
        _result(7, "c2", "已拒绝", error=True),
        _user(8, "不对，应该用 uv run pytest"),
        _compaction(9),
        _turn_end(10, 1),
    ]


def _denials(excinfo: pytest.ExceptionInfo[OriginRejected]) -> list[OriginDenial]:
    return [problem.reason for problem in excinfo.value.problems]


# ------------------------------------------------------------------ 类型白名单


def test_every_event_type_is_classified() -> None:
    """白名单与排除表必须**穷尽**事件类型闭集。

    这条挡的不是今天漏了哪一类，而是**明天新增一类**：加一个 `SessionEventType`
    而忘了判断它能不能当证据，会红在这里，而不是等到某条经历引用了它才被发现。
    """
    assert ORIGIN_EVENT_TYPES | set(ORIGIN_EXCLUDED_TYPES) == set(SessionEventType)
    assert not (ORIGIN_EVENT_TYPES & set(ORIGIN_EXCLUDED_TYPES))


def test_origin_never_accepts_something_the_digest_refuses_to_show() -> None:
    """白名单必须是 Digest 可引用类型的**子集**。

    否则会出现一种无解的循环：Digest 说"这一段不能当材料"，Origin 却要求"必须能当
    证据"。两者一旦分叉，来源就永远验不过，而报错会说"证据类型不对"——指向错误的
    方向。方向只能是"能当证据的必然能当材料"，反过来不成立。
    """
    assert ORIGIN_EVENT_TYPES <= CITABLE_EVENT_TYPES


def test_derived_text_is_never_evidence() -> None:
    """压缩摘要与裁剪提示是系统对历史的注解，不是历史本身。"""
    for kind in (SessionEventType.COMPACTION, SessionEventType.CONTEXT_TRIMMED):
        assert kind not in ORIGIN_EVENT_TYPES
        assert ORIGIN_EXCLUDED_TYPES[kind]


def test_the_models_own_words_are_not_evidence() -> None:
    """拿模型的措辞证明模型自己的结论是循环论证。"""
    assert SessionEventType.ASSISTANT_MESSAGE not in ORIGIN_EVENT_TYPES


# ------------------------------------------------------------------ 基础校验


def test_a_legal_origin_covers_call_and_result_together() -> None:
    """调用与结果**必须一起**通过：只带调用、丢下结果，最需要复核的那句就没了出处。"""
    result = verify_origin(_session(), session_id="s_a", seqs=(2, 3), turn=1)

    assert result.origin.session_id == "s_a"
    assert result.origin.seqs == (2, 3)
    assert result.origin.turn == 1
    assert [(item.seq, item.turn) for item in result.evidence] == [(2, 1), (3, 1)]
    assert [item.event_type for item in result.evidence] == [
        SessionEventType.TOOL_CALL,
        SessionEventType.TOOL_RESULT,
    ]


def test_seqs_are_normalized_to_ascending_order() -> None:
    """`Origin.seqs` 是给复核的人读的：顺序即读日志的顺序，不跟着调用方随手写。"""
    assert verify_origin(_session(), session_id="s_a", seqs=(3, 2), turn=1).origin.seqs == (2, 3)


def test_missing_session_is_rejected_of_a_seq_that_does_not_exist() -> None:
    """seq 不存在：可能是别的会话的，也可能是日志被截断——两种都拒绝。"""
    with pytest.raises(OriginRejected) as err:
        verify_origin(_session(), session_id="s_a", seqs=(2, 99), turn=1)
    assert _denials(err) == [OriginDenial.SEQ_MISSING]
    assert "99" in str(err.value)


def test_a_negative_or_non_integer_seq_is_rejected() -> None:
    """非法 seq 不猜、不修正。`True` 也算非法：它是 `int` 的子类，会被静默当成 1。"""
    for bad in (-1, "2", 1.5, True, None):
        with pytest.raises(OriginRejected) as err:
            verify_origin(_session(), session_id="s_a", seqs=(2, bad), turn=1)  # type: ignore[arg-type]
        assert OriginDenial.SEQ_INVALID in _denials(err)


def test_an_event_type_outside_the_whitelist_is_rejected() -> None:
    """引用压缩摘要：拒绝，并且说清是哪一条、什么类型。"""
    with pytest.raises(OriginRejected) as err:
        verify_origin(_session(), session_id="s_a", seqs=(2, 9), turn=1)
    assert _denials(err) == [OriginDenial.EVENT_TYPE]
    assert "9=compaction" in str(err.value)


def test_a_turn_mismatch_is_rejected() -> None:
    """事件真实存在、类型也对，但不是这一轮的——同样拒绝。

    允许它会让出处指向"另一轮里碰巧同名的那次调用"，而复核的人无从发现。
    """
    with pytest.raises(OriginRejected) as err:
        verify_origin(_session(), session_id="s_a", seqs=(2, 3), turn=7)
    assert _denials(err) == [OriginDenial.TURN_MISMATCH]


def test_mixing_legal_and_illegal_seqs_rejects_everything() -> None:
    """整体拒绝，不做"过滤后继续"。

    过滤会让一条被削过的来源看起来完整，而事后没人分得清"它只有两条证据"与
    "它有四条、两条被悄悄丢了"。
    """
    with pytest.raises(OriginRejected) as err:
        verify_origin(_session(), session_id="s_a", seqs=(2, 3, 99, 9), turn=1)
    assert set(_denials(err)) == {OriginDenial.SEQ_MISSING, OriginDenial.EVENT_TYPE}


def test_all_problems_are_reported_at_once() -> None:
    """一次报全：改一处再试一次、再报下一处，是把一条错误信息拆成五轮对话。"""
    with pytest.raises(OriginRejected) as err:
        verify_origin(_session(), session_id="s_a", seqs=(-1, 99), turn=9)
    assert OriginDenial.SEQ_INVALID in _denials(err)
    assert OriginDenial.SEQ_MISSING in _denials(err)


def test_a_duplicate_seq_is_rejected_rather_than_silently_deduped() -> None:
    """重复 seq 只有两种处理：规范化或拒绝。这里选拒绝，因为去重会掩盖调用方写错了。"""
    with pytest.raises(OriginRejected) as err:
        verify_origin(_session(), session_id="s_a", seqs=(2, 3, 2), turn=1)
    assert _denials(err) == [OriginDenial.DUPLICATE]
    assert "2" in str(err.value)


def test_an_empty_origin_is_rejected() -> None:
    """没有引用任何事件 = 不可复核的出处。只是普通结论的，应该用 `memory_write`。"""
    with pytest.raises(OriginRejected) as err:
        verify_origin(_session(), session_id="s_a", seqs=(), turn=1)
    assert _denials(err) == [OriginDenial.EMPTY]
    assert "memory_write" in str(err.value)


def test_an_absent_turn_is_filled_from_the_events() -> None:
    """调用方不断言轮次时，从真实事件推：同属一轮就记下来，跨轮就留空。"""
    same = verify_origin(_session(), session_id="s_a", seqs=(2, 3), turn=None)
    assert same.origin.turn == 1

    spanning = [*_session(), _turn_start(11, 2), _call(12, "c3", turn=2)]
    crossed = verify_origin(spanning, session_id="s_a", seqs=(2, 12), turn=None)
    # 只有一个格子的 `turn` 装不下两轮：留空比猜一个更诚实。
    assert crossed.origin.turn is None


def test_rejection_by_the_user_is_admissible_evidence() -> None:
    """用户拒绝并说明理由：这是唯一"证据就是用户原话"的一类，必须能引用。"""
    result = verify_origin(_session(), session_id="s_a", seqs=(4, 5, 6, 7), turn=1)
    assert [item.event_type for item in result.evidence] == [
        SessionEventType.TOOL_CALL,
        SessionEventType.APPROVAL_ASKED,
        SessionEventType.APPROVAL_DECIDED,
        SessionEventType.TOOL_RESULT,
    ]


# ------------------------------------------------------------------ 轮次推导


def test_approvals_inherit_the_turn_of_the_call_they_belong_to() -> None:
    """审批事件自己没有 `turn`，但它有 `tool_call_id`：问它审批的那次调用更准。"""
    turns = seq_turns(_session())
    assert turns[2] == 1
    assert turns[5] == 1  # approval/asked
    assert turns[6] == 1  # approval/decided


def test_a_user_message_belongs_to_the_turn_it_sits_in() -> None:
    """用户消息的载荷里没有 turn 字段：只能按位置推——落在哪两个 turn/start 之间。

    靠文本猜不可行：同一句话可以出现在任意两轮里。
    """
    events = [_turn_start(0, 1), _user(1, "改一下"), _turn_start(2, 2), _user(3, "再改一下")]
    turns = seq_turns(events)
    assert (turns[1], turns[3]) == (1, 2)


# ------------------------------------------------------------------ Digest → Origin


def _digest(**overrides: object) -> ExperienceDigest:
    base: dict[str, object] = {
        "kind": "failure_then_success",
        "turn": 1,
        "fingerprint": "0123456789ab",
        "headline": "手工构造",
        "evidence_seqs": (),
    }
    base.update(overrides)
    return ExperienceDigest(**base)  # type: ignore[arg-type]


def _tool(call: int, result: int | None, *, outcome: str = "ok") -> ToolEvidence:
    return ToolEvidence(
        call_seq=call,
        result_seq=result,
        name="shell",
        turn=1,
        step=0,
        arguments_json="{}",
        arguments_truncated=False,
        outcome=outcome,  # type: ignore[arg-type]
    )


def test_the_mapping_takes_every_event_the_digest_actually_cites() -> None:
    """调用、结果、计划、拒绝、纠正——Digest 引用了哪几段，来源就必须覆盖哪几段。"""
    digest = _digest(
        tools=(_tool(2, 3), _tool(4, 7, outcome="error")),
        plan=PlanEvidence(seq=1, items=(("跑测试", "completed"),)),
        rejection=RejectionEvidence(
            seqs=(5, 6), tool="shell", arguments_json="{}", note="不要动生产库", call_seq=4
        ),
        corrections=(Utterance(seq=8, text="应该用 uv run", truncated=False),),
    )

    assert origin_seqs_from_digest(digest) == (1, 2, 3, 4, 5, 6, 7, 8)


def test_a_call_without_a_result_keeps_its_seq_but_gains_none() -> None:
    """调了没结果：这次调用真实发生过，seq 要留；结果那半本来就空，不许补。"""
    digest = _digest(tools=(_tool(2, None, outcome="unknown"),))
    assert origin_seqs_from_digest(digest) == (2,)


def test_gaps_mark_the_seqs_that_must_not_become_evidence() -> None:
    """`missing` 与 `not_citable` 的 seq 一律剔除；`no_result` 的要留。"""
    digest = _digest(
        tools=(_tool(2, None, outcome="unknown"),),
        gaps=(
            DigestGap(seq=2, reason="no_result", detail="调了没结果"),
            DigestGap(seq=9, reason="not_citable", detail="派生文本"),
            DigestGap(seq=99, reason="missing", detail="不在本会话"),
        ),
    )
    assert origin_seqs_from_digest(digest) == (2,)


def test_omitted_seqs_are_never_promoted_to_evidence() -> None:
    """`omitted` 是"有但没抄进材料"：来源必须**严格等于**引用，不是等于"存在"。"""
    digest = _digest(tools=(_tool(2, 3),), omitted=(11, 13))
    assert origin_seqs_from_digest(digest) == (2, 3)


def test_foreign_failures_never_enter_the_local_origin() -> None:
    """跨会话重复失败只有计数与错误头：对方连 seq 都不该进本会话的来源。"""
    digest = _digest(
        tools=(_tool(2, 3),),
        foreign=(ForeignFailure(session_id="s_other", count=4, error_head="boom", seq=77),),
    )
    seqs = origin_seqs_from_digest(digest)
    assert seqs == (2, 3)
    assert 77 not in seqs


def test_a_real_signal_produces_a_verifiable_origin() -> None:
    """端到端：信号 → Digest → 映射出来的 seq 必须真的能在这份日志上验过。

    这条把三层的口径钉在一起：信号给的 seq 若有一半验不过，说明
    `evidence` 的语义与"可引用的证据"已经分家。
    """
    events = [
        _turn_start(0, 1),
        _call(1, "c1"),
        _result(2, "c1", "ModuleNotFoundError at line 42", error=True),
        _call(3, "c2"),
        _result(4, "c2", "3 passed"),
        _turn_end(5, 1),
    ]
    signals = detect_signals(events, turn=1)
    assert [signal.kind for signal in signals] == [SignalKind.FAILURE_THEN_SUCCESS]

    digest = build_digest(signals[0], events)
    seqs = origin_seqs_from_digest(digest)
    assert seqs == (1, 2, 3, 4)

    verified = verify_origin(events, session_id="s_a", seqs=seqs, turn=digest.turn)
    assert verified.origin.turn == 1
    assert verified.seqs == (1, 2, 3, 4)


def test_a_rejection_digest_maps_to_verifiable_seqs() -> None:
    """用户拒绝那一类：审批、调用、结果、以及那句纠正，**全都要**能追溯。"""
    events = _session()
    signals = detect_signals(events, turn=1)
    assert [signal.kind for signal in signals] == [SignalKind.REJECTED_WITH_REASON]

    digest = build_digest(signals[0], events)
    seqs = origin_seqs_from_digest(digest)
    # 拒绝的证据是 seq 4(call) / 5(asked) / 6(decided) / 7(result)，外加辅助证据 8。
    assert seqs == (4, 5, 6, 7, 8)

    verified = verify_origin(events, session_id="s_a", seqs=seqs, turn=1)
    assert verified.seqs == (4, 5, 6, 7, 8)


def test_the_memory_store_does_not_know_the_session_layer() -> None:
    """`store.py` 只认一个 Protocol，不认会话层。

    这条边一旦存在，"写入记忆"就要求有一份可读的事件日志——单测、迁移、离线修复
    全都会被拖上，而症状会是"忘了传 session store 就写不进记忆"。
    """
    import inspect

    from universal_agent.agent.context.memory.providers import store as store_module

    source = inspect.getsource(store_module)
    assert "agent.context.session" not in source
    assert "JsonlStore" not in source
    assert "SessionEvent" not in source


# ------------------------------------------------------------------ 跨轮窗口


def _two_turns(*, failure_turn: int = 1, success_turn: int = 2) -> list[SessionEvent]:
    """第 1 轮踩坑、下一轮用同一个调用成功——跨轮配对的最小形状。

    轮次号刻意可以拉开（`success_turn=5`），因为 `seq_turns` 只认事件自己写的数字，
    中间没有事件也不会让它错位。
    """
    return [
        _turn_start(0, failure_turn),
        _call(1, "c1", turn=failure_turn),
        _result(2, "c1", "ModuleNotFoundError: no module named pytest", error=True),
        _turn_end(3, failure_turn),
        _turn_start(4, success_turn),
        _call(5, "c2", turn=success_turn),
        _result(6, "c2", "3 passed"),
        _turn_end(7, success_turn),
    ]


class _Reader:
    """最小的 `SessionReader`：校验器要的只有 `load` 与 `read_meta`。"""

    def __init__(self, events: list[SessionEvent], *, parent: str | None = None) -> None:
        self._events = tuple(events)
        self._parent = parent

    async def load(self, session_id: str) -> tuple[SessionEvent, ...]:
        return self._events

    async def read_meta(self, session_id: str) -> SessionMeta:
        return SessionMeta(session_id=session_id, created=TS, parent_session=self._parent)


def test_cross_turn_evidence_passes_inside_the_declared_window() -> None:
    """失败在第 1 轮、成功在第 2 轮：给了窗口就该通过，且逐条记下真实轮次。"""
    result = verify_origin(
        _two_turns(), session_id="s_a", seqs=(1, 2, 5, 6), turn=2, span=LOOKBACK_TURNS
    )

    assert result.origin.turn == 2  # 锚点轮次，不是每一条各自的轮次
    assert result.origin.seqs == (1, 2, 5, 6)
    assert [(item.seq, item.turn) for item in result.evidence] == [(1, 1), (2, 1), (5, 2), (6, 2)]


def test_cross_turn_evidence_is_rejected_without_a_window() -> None:
    """同样的证据、不给窗口：拒绝。

    这条钉的是"不许悄悄放宽"：跨轮能过是因为调用方**明说**了窗口，不是因为校验器
    学会了猜。默认路径（`experience_write`）必须仍然是"正好这一轮"。
    """
    with pytest.raises(OriginRejected) as err:
        verify_origin(_two_turns(), session_id="s_a", seqs=(1, 2, 5, 6), turn=2)

    assert _denials(err) == [OriginDenial.TURN_MISMATCH]
    assert "[1, 2]" in str(err.value)


def test_evidence_older_than_the_window_is_rejected() -> None:
    """窗口是硬边界：第 1 轮的证据配第 5 轮的成功，3 轮回看够不着。"""
    with pytest.raises(OriginRejected) as err:
        verify_origin(
            _two_turns(failure_turn=1, success_turn=5),
            session_id="s_a",
            seqs=(1, 2, 5, 6),
            turn=5,
            span=LOOKBACK_TURNS,
        )

    assert _denials(err) == [OriginDenial.TURN_MISMATCH]
    # 错误里给出允许区间，运维一眼能看出是"窗口不够"而不是"证据是假的"。
    assert "2..5" in str(err.value)


def test_a_future_turn_is_never_inside_the_window() -> None:
    """上界同样是硬约束：窗口只能往回看，不能顺手把"未来那几轮"也包进来。"""
    with pytest.raises(OriginRejected) as err:
        verify_origin(
            _two_turns(), session_id="s_a", seqs=(1, 2, 5, 6), turn=1, span=LOOKBACK_TURNS
        )

    assert _denials(err) == [OriginDenial.TURN_MISMATCH]
    assert "[5, 6]" in str(err.value)


def test_the_anchor_turn_must_be_substantiated() -> None:
    """断言了第 2 轮，就至少要有一条证据真在第 2 轮。

    少了这条，把一整组第 1 轮的证据说成"第 2 轮的经验"也能过窗口——而 `Origin.turn`
    会指向一件这些证据谁都不在其中的事，读的人无从发现。
    """
    with pytest.raises(OriginRejected) as err:
        verify_origin(_two_turns(), session_id="s_a", seqs=(1, 2), turn=2, span=LOOKBACK_TURNS)

    assert _denials(err) == [OriginDenial.TURN_MISMATCH]
    assert "没有任何一条证据属于第 2 轮" in str(err.value)


def test_without_an_anchor_the_window_does_not_apply() -> None:
    """`turn=None` 时校验器从事件推轮次，`span` 不参与：跨轮就留空。"""
    result = verify_origin(
        _two_turns(), session_id="s_a", seqs=(1, 2, 5, 6), turn=None, span=LOOKBACK_TURNS
    )
    assert result.origin.turn is None


def test_the_window_is_no_wider_than_the_signal_that_needs_it() -> None:
    """窗口按信号逐条给：只有跨轮配对的 `failure_then_success` 有，其余一律 0。"""
    assert origin_turn_span(SignalKind.FAILURE_THEN_SUCCESS) == LOOKBACK_TURNS
    for kind in SignalKind:
        if kind is SignalKind.FAILURE_THEN_SUCCESS:
            continue
        assert origin_turn_span(kind) == 0, f"{kind} 不该有回看窗口"
    # 认不出来的 kind（旧日志的字符串、拼错的名字）：收紧到严格单轮，不是放开。
    assert origin_turn_span("no_such_signal") == 0
    assert origin_turn_span("") == 0


async def test_a_cross_turn_digest_verifies_end_to_end() -> None:
    """本次修复的回归用例：真实信号 → 真实 Digest → 来源校验必须通过。

    `failure_then_success` 的证据本来就横跨两轮。E1-3 里这条链路一条测试都没有
    （`verify_digest_origin` 在 `src/` 里也没有调用方），所以"整组同一轮"的断言一直
    没被撞到——直到要接线才发现它挡住了唯一一条真信号。
    """
    events = _two_turns()
    [signal] = detect_signals(events, turn=2)
    assert signal.kind is SignalKind.FAILURE_THEN_SUCCESS

    digest = build_digest(signal, events)
    assert digest.turn == 2

    verified = await verify_digest_origin(digest, _Reader(events), session_id="s_a")

    assert verified.seqs == (1, 2, 5, 6)
    assert verified.origin.turn == 2
    assert [(item.seq, item.turn) for item in verified.evidence] == [(1, 1), (2, 1), (5, 2), (6, 2)]


async def test_a_single_turn_digest_stays_strict() -> None:
    """不给窗口的信号，混进上一轮的 seq 仍然被拒——分布是按 kind 的，不是全局的。"""
    events = _two_turns()
    digest = _digest(kind="procedure_completed", turn=2, tools=(_tool(1, 2, outcome="error"),))

    with pytest.raises(OriginRejected) as err:
        await verify_digest_origin(digest, _Reader(events), session_id="s_a")

    assert _denials(err) == [OriginDenial.TURN_MISMATCH]


def test_the_window_does_not_let_derived_text_in() -> None:
    """窗口只放宽轮次：类型白名单一条都没松，`compaction` 依然进不来。"""
    events = [*_two_turns(), _compaction(8)]

    with pytest.raises(OriginRejected) as err:
        verify_origin(events, session_id="s_a", seqs=(1, 2, 8), turn=2, span=LOOKBACK_TURNS)

    assert _denials(err) == [OriginDenial.EVENT_TYPE]
    assert "8=compaction" in str(err.value)


def test_seq_turns_attributes_a_result_to_the_call_it_answers() -> None:
    """结果写在下一轮开始之后，仍归到它回答的那次调用。

    会话恢复时 `repair` 会补写合成结果，那些结果确实可能出现在后面的轮次里。按位置
    推会把它记到"当前这一轮"，于是同一份日志里信号说第 1 轮、校验说第 2 轮——两边
    单独看都自洽，凑在一起就是一条验不过的经验。
    """
    events = [
        _turn_start(0, 1),
        _call(1, "c1", turn=1),
        _turn_end(2, 1),
        _turn_start(3, 2),
        _result(4, "c1", "补写的合成结果", error=True),
    ]
    turns = seq_turns(events)
    assert turns[1] == 1
    assert turns[4] == 1  # 不是位置推断出来的 2
    assert uncertain_seqs(events) == frozenset()

    # 载荷坏掉就问不出 call_id。位置仍然记下来（`seq_turns` 是纯视图），但这颗 seq
    # 从此**不能当证据**——见下一条用例。
    broken = [_turn_start(0, 2), _event(1, SessionEventType.TOOL_RESULT, message={"oops": 1})]
    assert seq_turns(broken)[1] == 2
    assert uncertain_seqs(broken) == frozenset({1})


def test_a_result_that_cannot_be_attributed_is_refused_as_evidence() -> None:
    """归属不确定的结果**必须拒绝**，不许按位置猜一轮收下。

    `tool/result` 自己的载荷里没有轮次，它的轮次来自"它回答的那次调用"。载荷坏掉时
    只剩位置可用，而位置会骗人：恢复时 `repair` 补写的合成结果正好落在下一轮开始
    之后。收下它，等于让一条经历声称"属于第 2 轮"，而它的证据其实属于第 1 轮——
    这句话没人核得出来，校验存在的意义就没了。
    """
    events = [
        *_two_turns(),
        # 坏载荷：位置在第 2 轮里，但它回答的可能是第 1 轮那次调用。
        _event(9, SessionEventType.TOOL_RESULT, message={"oops": 1}),
    ]

    # 6 属于第 2 轮（窗口没问题），9 的轮次定不下来 → 只该报这一条。
    with pytest.raises(OriginRejected) as err:
        verify_origin(events, session_id="s_a", seqs=(6, 9), turn=2)

    assert _denials(err) == [OriginDenial.TURN_UNCERTAIN]
    assert "9" in str(err.value)


def test_a_result_whose_call_is_missing_is_refused_too() -> None:
    """知道它回答哪次调用、但那次调用不在日志里，同样定不下来。

    这不是假想的场景：日志被截断、或者只加载了后半段时，`tool_call_id` 是有的，
    对应的事件却不在手上。此时按位置推出来的轮次没有任何依据。
    """
    events = [
        _turn_start(0, 1),
        _event(
            1,
            SessionEventType.TOOL_RESULT,
            message=message_payload(
                ToolResultMessage(tool_call_id="c_lost", content=[TextBlock(text="ok")])
            ),
        ),
    ]

    assert uncertain_seqs(events) == frozenset({1})
    with pytest.raises(OriginRejected) as err:
        verify_origin(events, session_id="s_a", seqs=(1,), turn=1)
    assert _denials(err) == [OriginDenial.TURN_UNCERTAIN]


def test_an_approval_without_its_call_is_not_uncertain() -> None:
    """审批事件不受这条约束：它写在执行**之前**，位置就是它的轮次。

    把它一起判成"定不下来"，会让所有"用户拒绝了某个操作"的证据全部作废——
    而那是证据最强的一类。
    """
    events = [
        _turn_start(0, 1),
        _event(1, SessionEventType.APPROVAL_ASKED, tool_call_id="c1", tool="shell", danger="write"),
    ]
    assert uncertain_seqs(events) == frozenset()
    verified = verify_origin(events, session_id="s_a", seqs=(1,), turn=1)
    assert [(item.seq, item.turn) for item in verified.evidence] == [(1, 1)]


def test_uncertainty_survives_the_cross_turn_window() -> None:
    """窗口放宽的是"允许往回几轮"，不是"允许不知道是第几轮"。

    一个猜出来的轮次进窗口只是换了个方式让它过，所以这条判定排在窗口**之前**。
    """
    events = [
        *_two_turns(),
        _event(9, SessionEventType.TOOL_RESULT, message={"oops": 1}),
    ]

    # 5 是第 2 轮（锚点被兑现），9 定不下来 → 仍然只因为"定不下来"被拒。
    with pytest.raises(OriginRejected) as err:
        verify_origin(events, session_id="s_a", seqs=(5, 9), turn=2, span=LOOKBACK_TURNS)

    assert _denials(err) == [OriginDenial.TURN_UNCERTAIN]


# ------------------------------------------------------------------ 模型不可改


def test_the_origin_model_has_no_verification_flag() -> None:
    """`Origin` 刻意不带 `verified` 字段。

    存一个布尔值，旧记录读出来就带一个"没验证过"的默认值，而它看起来与"验证过"
    只差一个真值——迟早有人把它当事实读。可信度靠"谁能写它"保证，不靠字段。
    """
    assert set(Origin.model_fields) == {"session_id", "seqs", "turn"}


def test_an_old_origin_still_parses() -> None:
    """历史记录里只有 session_id，其余字段缺省——必须原样读出来，不回填、不改写。"""
    legacy = Origin.model_validate({"session_id": "s_legacy"})
    assert legacy.seqs == ()
    assert legacy.turn is None
    assert legacy.model_dump(exclude_none=True) == {"session_id": "s_legacy", "seqs": ()}
    # 反序列化再序列化不新增键：旧文件不因为这段代码存在而被改写。
    assert set(legacy.model_dump(exclude_none=True)) == {"session_id", "seqs"}
