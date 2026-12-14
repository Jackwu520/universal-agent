"""经验信号检测的契约测试。

测的不是"能不能跑"，而是四件会悄悄坏掉的事：

1. **两个键不能混用**。成功那一次没有 error code，用失败指纹去找它的成功配对
   永远找不到；反过来，同名工具参数不同是常态，用调用身份去判"同一个坑"会把
   两次无关的失败算成重复。
2. **`evidence` 必须全在当前会话里**。它会被原样写进 `Origin.seqs`，一旦混进
   别的会话的 seq，服务端复核要么失败，要么"通过但指向无关的事"。
3. **文本纠正不能单独触发**。否定词在正常请求里太常见，单凭它开一次提炼，
   用户会发现系统总在记他没打算纠正的事。
4. **一轮只出一条**。同一轮里"踩坑又成功"和"顺手做完流程"都提炼，等于一次
   任务换两条记忆，而噪声的代价是信任。

归一化口径与 `DriftDetector` 共用 `agent/kernel/types/fingerprint.py`，
这里另有一条测试钉住"两边不许分家"。
"""

from __future__ import annotations

from datetime import UTC, datetime

from universal_agent.agent.context.experience.signals import (
    ExperienceSignal,
    ForeignFailure,
    SignalKind,
    detect_signals,
    extract_attempts,
    plan_snapshots,
)
from universal_agent.agent.context.session.events import (
    SessionEvent,
    SessionEventType,
    message_payload,
)
from universal_agent.agent.intelligence.contracts.types import (
    TextBlock,
    ToolResultMessage,
    UserMessage,
)
from universal_agent.agent.kernel.types.fingerprint import (
    call_identity,
    canonical_json,
    error_head,
    failure_key,
)

TS = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


# ------------------------------------------------------------------ 构造


def _event(seq: int, kind: SessionEventType, **data: object) -> SessionEvent:
    return SessionEvent(seq=seq, ts=TS, type=kind, data=dict(data))


def _turn_start(seq: int, turn: int) -> SessionEvent:
    return _event(seq, SessionEventType.TURN_START, turn=turn, permission="allow")


def _turn_end(seq: int, turn: int, reason: str = "completed") -> SessionEvent:
    return _event(seq, SessionEventType.TURN_END, turn=turn, reason=reason)


def _call(
    seq: int,
    call_id: str,
    name: str,
    arguments: dict[str, object],
    *,
    turn: int = 1,
    step: int = 0,
) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.TOOL_CALL,
        tool_call_id=call_id,
        name=name,
        arguments=arguments,
        turn=turn,
        step=step,
    )


def _result(
    seq: int,
    call_id: str,
    text: str,
    *,
    error: bool = False,
    code: str | None = None,
    arguments: dict[str, object] | None = None,
) -> SessionEvent:
    payload = message_payload(
        ToolResultMessage(tool_call_id=call_id, content=[TextBlock(text=text)], is_error=error)
    )
    extra: dict[str, object] = {"message": payload, "code": code}
    if arguments is not None:
        extra["arguments"] = arguments
    return _event(seq, SessionEventType.TOOL_RESULT, **extra)


def _user(seq: int, text: str) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.USER_MESSAGE,
        message=message_payload(UserMessage(content=[TextBlock(text=text)])),
    )


def _todo(seq: int, turn: int, items: list[tuple[str, str]], *, step: int = 0) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.TODO_UPDATE,
        todos=[{"content": content, "status": status} for content, status in items],
        turn=turn,
        step=step,
    )


def _asked(seq: int, call_id: str, tool: str) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.APPROVAL_ASKED,
        tool_call_id=call_id,
        tool=tool,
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


def _fail_then_retry() -> list[SessionEvent]:
    """turn 1 里同一条命令失败一次、重试成功。"""
    return [
        _turn_start(0, 1),
        _call(1, "c1", "shell", {"command": "pytest -q"}),  # 0
        _result(2, "c1", "ModuleNotFoundError", error=True, code="TOOL_FAILED"),
        _call(3, "c2", "shell", {"command": "pytest -q"}, step=1),
        _result(4, "c2", "3 passed"),
        _turn_end(5, 1),
    ]


def _shift(events: list[SessionEvent], offset: int) -> list[SessionEvent]:
    """整体平移 seq。拼装测试日志时用它避开重号——重号的日志不是合法日志。"""
    return [event.model_copy(update={"seq": event.seq + offset}) for event in events]


def _kinds(signals: tuple[ExperienceSignal, ...]) -> list[SignalKind]:
    return [signal.kind for signal in signals]


# ------------------------------------------------------------------ 归一化口径


def test_call_identity_ignores_key_order_but_not_values() -> None:
    """键序不同算同一个动作；值不同不算。"""
    assert call_identity("shell", {"a": 1, "b": 2}) == call_identity("shell", {"b": 2, "a": 1})
    assert call_identity("shell", {"a": 1}) != call_identity("shell", {"a": 2})
    assert call_identity("shell", {"a": 1}) != call_identity("read_file", {"a": 1})


def test_failure_key_erases_digits_in_the_error_text() -> None:
    """`line 42` 与 `line 43` 是同一个坑。"""
    left = failure_key("shell", {"c": 1}, code="E", message="error at line 42")
    right = failure_key("shell", {"c": 1}, code="E", message="error at line 43")
    assert left == right
    assert left != failure_key("shell", {"c": 1}, code="OTHER", message="error at line 42")


def test_failure_key_keeps_digits_in_the_arguments() -> None:
    """参数里的数字不能抹：`--port 8080` 与 `--port 8081` 是两次不同的调用。"""
    left = failure_key("shell", {"c": "run --port 8080"}, code="E", message="boom")
    right = failure_key("shell", {"c": "run --port 8081"}, code="E", message="boom")
    assert left != right


def test_drift_signature_uses_the_shared_normalizer() -> None:
    """漂移检测与经验信号必须同一份口径，否则同一次失败在两处说法相反。

    这里断言的是**行为**而不是"调用了某个函数"：键序被归一、数字被抹平、
    截断到 160。哪天有人把 `_signature` 改回自己那套，这条会红。
    """
    from universal_agent.agent.runtime.agent_loop.drift import _signature

    signature = _signature("shell", {"b": 2, "a": 1}, code="E", content="error at line 42")
    assert signature == (
        "shell",
        canonical_json({"a": 1, "b": 2}),
        "E",
        "error at line #",
    )
    assert signature[3] == error_head("error at line 42")


# ------------------------------------------------------------------ 事件解析


def test_extract_attempts_pairs_result_through_the_message_payload() -> None:
    """`tool/result` 的 `data` 里没有 `tool_call_id`，它在消息载荷里。

    去 `data` 上找只会静默拿到 None，然后把所有结果算成"无主"——一个不报错的错。
    """
    attempts = extract_attempts(_fail_then_retry())
    assert [attempt.call_id for attempt in attempts] == ["c1", "c2"]
    assert [attempt.result_seq for attempt in attempts] == [2, 4]
    assert [attempt.is_error for attempt in attempts] == [True, False]


def test_extract_attempts_prefers_the_rewritten_arguments() -> None:
    """`pre-execute` 改写后的参数才是"实际执行"的那份。"""
    events = [
        _turn_start(0, 1),
        _call(1, "c1", "read_file", {"path": "/etc/passwd"}),
        _result(2, "c1", "ok", arguments={"path": "jail/etc/passwd"}),
    ]
    attempt = extract_attempts(events)[0]
    assert attempt.arguments == {"path": "jail/etc/passwd"}
    assert attempt.identity == call_identity("read_file", {"path": "jail/etc/passwd"})


def test_extract_attempts_ignores_a_result_without_a_call() -> None:
    """有结果没调用：日志被截断过，或者这是另一段历史的尾巴。编一个调用出来只会让它参与配对。"""
    events = [_turn_start(0, 1), _result(1, "ghost", "无人认领")]
    assert extract_attempts(events) == ()


def test_extract_attempts_skips_a_corrupt_result_payload() -> None:
    """坏载荷跳过，不让一条脏数据废掉整轮检测。"""
    events = [
        _turn_start(0, 1),
        _call(1, "c1", "shell", {"command": "ls"}),
        _event(2, SessionEventType.TOOL_RESULT, code="TOOL_FAILED"),
    ]
    assert extract_attempts(events) == ()


def test_a_call_without_a_result_is_not_a_success() -> None:
    """没等到结果的调用既不是成功也不是失败。"""
    events = [
        _turn_start(0, 1),
        _call(1, "c1", "shell", {"command": "sleep 9"}),
        _call(2, "c2", "shell", {"command": "sleep 9"}, step=1),
        _result(3, "c2", "done"),
        _turn_end(4, 1),
    ]
    assert detect_signals(events, turn=1) == ()


# ------------------------------------------------------------------ 失败后成功


def test_failure_then_success_pairs_by_call_identity() -> None:
    signals = detect_signals(_fail_then_retry(), turn=1)
    assert _kinds(signals) == [SignalKind.FAILURE_THEN_SUCCESS]
    signal = signals[0]
    assert signal.failure is not None and signal.success is not None
    assert signal.failure.call_seq == 1 and signal.success.call_seq == 3
    assert signal.evidence == (1, 2, 3, 4)


def test_failure_then_success_needs_a_failure_first() -> None:
    """先成功后失败不是"失败后成功"。"""
    events = [
        _turn_start(0, 1),
        _call(1, "c1", "shell", {"command": "pytest"}),
        _result(2, "c1", "ok"),
        _call(3, "c2", "shell", {"command": "pytest"}, step=1),
        _result(4, "c2", "boom", error=True, code="TOOL_FAILED"),
        _turn_end(5, 1),
    ]
    assert detect_signals(events, turn=1) == ()


def test_failure_then_success_ignores_a_different_command() -> None:
    """参数不同就是不同的动作。同名工具换了做法在 E1 里识别不了——

    这是刻意的：`shell` 的每一次调用名字都叫 `shell`，按名字配对会把任意两条
    无关命令连起来。缺口记在交接里，不在这里用模糊匹配去补。
    """
    events = [
        _turn_start(0, 1),
        _call(1, "c1", "shell", {"command": "pytest"}),
        _result(2, "c1", "no module named pytest", error=True, code="TOOL_FAILED"),
        _call(3, "c2", "shell", {"command": "python -m pytest"}, step=1),
        _result(4, "c2", "3 passed"),
        _turn_end(5, 1),
    ]
    assert detect_signals(events, turn=1) == ()


def test_failure_then_success_can_cross_one_turn_but_not_many() -> None:
    """第 1 轮踩坑、第 2 轮改好算数；隔了 5 轮就不算——中间用户可能换了话题。"""
    events = [
        _turn_start(0, 1),
        _call(1, "c1", "shell", {"command": "pytest"}),
        _result(2, "c1", "locked", error=True, code="TOOL_FAILED"),
        _turn_end(3, 1),
        _turn_start(4, 2),
        _call(5, "c2", "shell", {"command": "pytest"}, turn=2),
        _result(6, "c2", "ok"),
        _turn_end(7, 2),
        _turn_start(8, 6),
        _call(9, "c3", "shell", {"command": "pytest"}, turn=6),
        _result(10, "c3", "ok"),
        _turn_end(11, 6),
    ]
    assert _kinds(detect_signals(events, turn=2)) == [SignalKind.FAILURE_THEN_SUCCESS]
    # 第 6 轮距第 1 轮 5 轮，超出 LOOKBACK_TURNS=3。
    assert detect_signals(events, turn=6) == ()


def test_a_stale_success_does_not_fire_later() -> None:
    """成功必须发生在本轮。否则同一件事会在后续每一轮里被重新报一次。"""
    events = [*_fail_then_retry(), _turn_start(6, 2), _turn_end(7, 2)]
    assert detect_signals(events, turn=2) == ()


# ------------------------------------------------------------------ 用户拒绝


def _rejected(note: str | None, *, approved: bool = False, turn: int = 1) -> list[SessionEvent]:
    seq = 0
    events = [_turn_start(seq, turn)]
    seq += 1
    events.append(_call(seq, "c1", "shell", {"command": "rm -rf build"}, turn=turn))
    seq += 1
    events.append(_asked(seq, "c1", "shell"))
    seq += 1
    events.append(_decided(seq, "c1", approved=approved, note=note))
    seq += 1
    events.append(
        _result(
            seq,
            "c1",
            "denied by user" if not approved else "ran",
            error=not approved,
            code="TOOL_DENIED" if not approved else None,
        )
    )
    seq += 1
    events.append(_turn_end(seq, turn))
    return events


def test_rejection_with_a_reason_is_a_signal_on_its_own() -> None:
    """用户亲手点了否、还写了理由：证据就是原话，不需要凑阈值。"""
    signals = detect_signals(_rejected("别删构建目录，我还要用"), turn=1)
    assert _kinds(signals) == [SignalKind.REJECTED_WITH_REASON]
    signal = signals[0]
    assert signal.rejection_note == "别删构建目录，我还要用"
    assert signal.rejected is not None and signal.rejected.name == "shell"
    assert signal.approval_seqs == (2, 3)
    assert signal.evidence == (1, 2, 3, 4)


def test_a_rejection_without_a_reason_is_not_a_signal() -> None:
    """只点了否、没写理由：不知道否的是"这次"还是"这类"，写不出可复用的经验。"""
    assert detect_signals(_rejected(None), turn=1) == ()
    assert detect_signals(_rejected("   "), turn=1) == ()


def test_an_approved_call_is_not_a_rejection() -> None:
    assert detect_signals(_rejected("可以", approved=True), turn=1) == ()


def test_a_rejection_from_another_turn_is_not_reported_now() -> None:
    events = _rejected("别删")
    events.extend([_turn_start(6, 2), _turn_end(7, 2)])
    assert detect_signals(events, turn=2) == ()


# ------------------------------------------------------------------ 跨会话重复失败


def _foreign(fingerprint: str) -> dict[str, tuple[ForeignFailure, ...]]:
    return {
        fingerprint: (ForeignFailure(session_id="s_old", count=2, error_head="locked", seq=99),)
    }


def test_repeat_failure_uses_the_failure_fingerprint() -> None:
    events = [
        _turn_start(0, 1),
        _call(1, "c1", "shell", {"command": "pytest"}),
        _result(2, "c1", "locked: file in use", error=True, code="TOOL_FAILED"),
        _turn_end(3, 1),
    ]
    local = failure_key(
        "shell", {"command": "pytest"}, code="TOOL_FAILED", message="locked: file in use"
    )
    signals = detect_signals(events, turn=1, foreign_failures=_foreign(local))
    assert _kinds(signals) == [SignalKind.REPEAT_FAILURE]
    assert signals[0].foreign[0].session_id == "s_old"


def test_repeat_failure_does_not_match_a_different_error() -> None:
    """同一个命令、不同的错，不是同一个坑。"""
    events = [
        _turn_start(0, 1),
        _call(1, "c1", "shell", {"command": "pytest"}),
        _result(2, "c1", "locked: file in use", error=True, code="TOOL_FAILED"),
        _turn_end(3, 1),
    ]
    other = failure_key("shell", {"command": "pytest"}, code="TOOL_FAILED", message="timeout")
    assert detect_signals(events, turn=1, foreign_failures=_foreign(other)) == ()


def test_repeat_failure_never_puts_a_foreign_seq_into_the_evidence() -> None:
    """`evidence` 会被原样写进 `Origin.seqs`，只能有当前会话的 seq。

    对方会话的 seq 一旦混进来，复核要么失败，要么"通过但指向无关的事"。
    """
    events = [
        _turn_start(0, 1),
        _call(1, "c1", "shell", {"command": "pytest"}),
        _result(2, "c1", "locked", error=True, code="TOOL_FAILED"),
        _turn_end(3, 1),
    ]
    local = failure_key("shell", {"command": "pytest"}, code="TOOL_FAILED", message="locked")
    signal = detect_signals(events, turn=1, foreign_failures=_foreign(local))[0]
    assert 99 not in signal.evidence
    assert max(signal.evidence) < len(events)


# ------------------------------------------------------------------ 流程


def _procedure(*, items: list[tuple[str, str]], calls: int = 6, reason: str = "completed"):
    events: list[SessionEvent] = [_turn_start(0, 1)]
    seq = 1
    for index in range(calls):
        name = "shell" if index % 2 == 0 else "read_file"
        events.append(_call(seq, f"c{index}", name, {"n": index}, step=index))
        seq += 1
        events.append(_result(seq, f"c{index}", "ok"))
        seq += 1
    events.append(_todo(seq, 1, items, step=calls))
    seq += 1
    events.append(_turn_end(seq, 1, reason=reason))
    return events


def test_procedure_is_detected_from_a_completed_plan_and_enough_calls() -> None:
    events = _procedure(
        items=[("读实现", "completed"), ("写代码", "completed"), ("跑测试", "completed")]
    )
    signals = detect_signals(events, turn=1)
    assert _kinds(signals) == [SignalKind.PROCEDURE_COMPLETED]
    assert signals[0].plan is not None and signals[0].plan.all_completed
    assert signals[0].tools_used == ("read_file", "shell")
    assert signals[0].steps == 6


def test_procedure_needs_a_completed_plan() -> None:
    events = _procedure(
        items=[("读实现", "completed"), ("写代码", "in_progress"), ("跑测试", "pending")]
    )
    assert detect_signals(events, turn=1) == ()


def test_procedure_needs_enough_distinct_calls() -> None:
    events = _procedure(
        items=[("读实现", "completed"), ("写代码", "completed"), ("跑测试", "completed")],
        calls=4,
    )
    assert detect_signals(events, turn=1) == ()


def test_procedure_is_skipped_when_the_turn_did_not_complete() -> None:
    events = _procedure(
        items=[("读实现", "completed"), ("写代码", "completed"), ("跑测试", "completed")],
        reason="blocked",
    )
    assert detect_signals(events, turn=1) == ()


def test_procedure_is_skipped_when_a_call_is_still_failing() -> None:
    """留着未收尾的失败，等于把"半途而废"当成"验证过的流程"记下来。"""
    events = _procedure(
        items=[("读实现", "completed"), ("写代码", "completed"), ("跑测试", "completed")]
    )
    # 把最后一次调用的结果换成失败：它的 identity 最后状态就是失败。
    seq = len(events) - 2
    broken = [
        *events[: seq - 1],
        _result(seq, "c5", "boom", error=True, code="TOOL_FAILED"),
        *events[seq + 1 :],
    ]
    assert detect_signals(broken, turn=1) == ()


def test_plan_snapshot_uses_the_last_one_in_the_turn() -> None:
    """同一轮可能写了两次计划，只有最后落盘的那份是事实。"""
    events = [
        _turn_start(0, 1),
        _todo(1, 1, [("做一半", "in_progress")], step=0),
        _todo(2, 1, [("读实现", "completed"), ("写代码", "completed")], step=1),
    ]
    snapshots = plan_snapshots(events)
    assert len(snapshots) == 2
    assert snapshots[-1].completed == 2


# ------------------------------------------------------------------ 辅助证据


def test_correction_text_is_attached_as_auxiliary_evidence() -> None:
    events = [_turn_start(0, 1), _user(1, "不对，应该先装依赖")]
    events += _shift(_fail_then_retry()[1:], 1)
    signal = detect_signals(events, turn=1)[0]
    assert signal.correction_seqs == (1,)
    assert 1 in signal.evidence


def test_a_plain_request_is_not_treated_as_a_correction() -> None:
    events = [_turn_start(0, 1), _user(1, "帮我跑一下测试")]
    events += _shift(_fail_then_retry()[1:], 1)
    signal = detect_signals(events, turn=1)[0]
    assert signal.correction_seqs == ()
    assert 1 not in signal.evidence


def test_a_correction_alone_never_triggers_extraction() -> None:
    """否定词在正常请求里太常见。单凭它开一次提炼，用户会发现系统总在记

    他没打算纠正的事——这类噪声比漏记更伤信任。
    """
    events = [_turn_start(0, 1), _user(1, "不对，不是这个文件"), _turn_end(2, 1)]
    assert detect_signals(events, turn=1) == ()


# ------------------------------------------------------------------ 收敛


def test_only_one_signal_per_turn_by_default() -> None:
    """一轮同时命中"踩坑又成功"和"被用户拒绝"时，默认只留一条。"""
    events = [
        _turn_start(0, 1),
        _user(1, "不对，先跑测试"),
        _call(2, "c1", "shell", {"command": "pytest"}, step=1),
        _result(3, "c1", "boom", error=True, code="TOOL_FAILED"),
        _call(4, "c2", "shell", {"command": "pytest"}, step=2),
        _result(5, "c2", "ok"),
        _call(6, "c3", "shell", {"command": "rm -rf build"}, step=3),
        _asked(7, "c3", "shell"),
        _decided(8, "c3", approved=False, note="别删"),
        _result(9, "c3", "denied by user", error=True, code="TOOL_DENIED"),
        _turn_end(10, 1),
    ]
    signals = detect_signals(events, turn=1)
    assert _kinds(signals) == [SignalKind.REJECTED_WITH_REASON]
    assert _kinds(detect_signals(events, turn=1, max_signals=4)) == [
        SignalKind.REJECTED_WITH_REASON,
        SignalKind.FAILURE_THEN_SUCCESS,
    ]


def test_signals_without_any_tool_attempt_are_empty() -> None:
    events = [_turn_start(0, 1), _user(1, "你好"), _turn_end(2, 1)]
    assert detect_signals(events, turn=1) == ()


def test_duplicate_signals_of_the_same_kind_collapse() -> None:
    """同一条命令失败/重试两轮，同一指纹不重复上报。"""
    events = _fail_then_retry()
    events.extend(
        [
            _call(6, "c3", "shell", {"command": "pytest -q"}, step=1),
            _result(7, "c3", "ModuleNotFoundError", error=True, code="TOOL_FAILED"),
            _call(8, "c4", "shell", {"command": "pytest -q"}, step=2),
            _result(9, "c4", "3 passed"),
            _turn_end(10, 1),
        ]
    )
    signals = detect_signals(events, turn=1, max_signals=4)
    assert len(signals) == 1
