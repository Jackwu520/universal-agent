"""引用校验（Evidence）的契约测试。

`evidence.py` 只回答一个问题：**候选声称的那句原文，到底在不在它引用的事件里。**
围绕这句，这里测五件会悄悄坏掉的事：

1. **不许"大概像"**。它只做无信息损失的归一（去空白、去 digest 的 `| ` 前缀），
   不做模糊匹配——模糊匹配会把"模型记错了词"判成通过，而这道校验的全部价值就是
   给出"在不在"的确定答案。
2. **不许只搜一半**。`tool/call` 的参数在 `data` 里、`tool/result` 的正文在消息载荷里：
   只取一边，会造成"原文就在事件里却被判成查无实据"。
3. **不许拿别人的事件凑**。引用列表之外的事件里即使有那句原文，也不算命中。
4. **太短的摘录不算证据**。"ok" / "Error" 这类片段在任何事件里都能命中，放行它等于
   让校验退化成"总能通过"。
5. **拒绝信息不泄漏**。错误文本只说 seq 与原因，不带正文、不带路径。

边界也要钉住：**通过校验不等于结论正确**。逐字命中只证明"这句话在那里出现过"，
证明不了"由它推出的结论成立"——这条写在模块头，也在 `test_..._does_not_claim_semantics`
里以一个"引用为真、结论无关"的用例固定下来。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from universal_agent.agent.context.experience.evidence import (
    QUOTE_MAX_CHARS,
    QUOTE_MIN_CHARS,
    EvidenceDenial,
    EvidenceRejected,
    build_evidence_verifier,
    event_text,
    normalize_quote,
    verify_quote,
    verify_quote_in,
)
from universal_agent.agent.context.experience.origin import OriginScope
from universal_agent.agent.context.session.events import (
    SessionEvent,
    SessionEventType,
    message_payload,
)
from universal_agent.agent.context.session.store import SessionMeta
from universal_agent.agent.intelligence.contracts.types import (
    TextBlock,
    ToolResultMessage,
    UserMessage,
)
from universal_agent.agent.kernel.exceptions.errors import ErrorCode, SessionError
from universal_agent.agent.kernel.types.ids import SessionId

TS = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


# ------------------------------------------------------------------ 构造


def _event(seq: int, kind: SessionEventType, **data: object) -> SessionEvent:
    return SessionEvent(seq=seq, ts=TS, type=kind, data=dict(data))


def _call(seq: int, *, command: str = "pytest -q", turn: int = 1) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.TOOL_CALL,
        tool_call_id="c1",
        name="shell",
        arguments={"command": command},
        turn=turn,
        step=0,
    )


def _result(seq: int, text: str = "3 passed", *, error: bool = False) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.TOOL_RESULT,
        message=message_payload(
            ToolResultMessage(tool_call_id="c1", content=[TextBlock(text=text)], is_error=error)
        ),
        code="TOOL_FAILED" if error else None,
    )


def _user(seq: int, text: str) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.USER_MESSAGE,
        message=message_payload(UserMessage(content=[TextBlock(text=text)])),
    )


EVENTS = [
    _call(1),
    _result(2, "collected 3 items\n3 passed in 0.12s"),
    _user(3, "以后跑测试前先清一下缓存"),
]


def _reasons(excinfo: pytest.ExceptionInfo[EvidenceRejected]) -> list[EvidenceDenial]:
    return [problem.reason for problem in excinfo.value.problems]


# ------------------------------------------------------------------ 命中


def test_a_verbatim_quote_from_a_tool_result_passes() -> None:
    verified = verify_quote(EVENTS, seqs=[1, 2], quote="3 passed in 0.12s")

    assert verified.seqs == (2,)
    assert verified.quote == "3 passed in 0.12s"


def test_a_quote_from_the_call_arguments_passes() -> None:
    """参数只在 `data` 里——只搜消息载荷的实现会把这条误拒。"""
    assert verify_quote(EVENTS, seqs=[1], quote="pytest -q").seqs == (1,)


def test_a_quote_from_a_user_message_passes() -> None:
    assert verify_quote(EVENTS, seqs=[3], quote="跑测试前先清一下缓存").seqs == (3,)


def test_whitespace_differences_do_not_matter() -> None:
    """模型抄长句时换行、缩进、多空格是常态，这些不改变内容。"""
    quoted = "collected 3 items\n     3 passed"
    assert verify_quote(EVENTS, seqs=[2], quote=quoted).seqs == (2,)


def test_the_digest_fence_prefix_is_stripped() -> None:
    """`digest._fence` 给每行加了 `| `。模型会连前缀一起抄——那是展示装饰，不是证据。"""
    assert verify_quote(EVENTS, seqs=[2], quote="| 3 passed in 0.12s").seqs == (2,)
    assert verify_quote(EVENTS, seqs=[2], quote="     | collected 3 items").seqs == (2,)


def test_hits_are_reported_for_every_matching_seq() -> None:
    events = [*EVENTS, _user(4, "3 passed")]
    assert verify_quote(events, seqs=[2, 4], quote="3 passed").seqs == (2, 4)


# ------------------------------------------------------------------ 拒绝


def test_a_quote_that_is_absent_is_rejected() -> None:
    with pytest.raises(EvidenceRejected) as excinfo:
        verify_quote(EVENTS, seqs=[1, 2], quote="先清缓存再跑，否则一定失败")

    assert _reasons(excinfo) == [EvidenceDenial.QUOTE_ABSENT]


def test_a_quote_from_an_uncited_event_is_rejected() -> None:
    """原文在会话里、但不在**被引用的那几条**里：不算命中。引用要严格等于依据。

    这里刻意选一句 ≥ `QUOTE_MIN_CHARS` 的原文：太短的话会先撞长度闸门，
    测到的就不是"引用范围之外"这条规则了。
    """
    assert len("跑测试前先清一下缓存") >= QUOTE_MIN_CHARS

    with pytest.raises(EvidenceRejected) as excinfo:
        verify_quote(EVENTS, seqs=[1], quote="跑测试前先清一下缓存")

    assert _reasons(excinfo) == [EvidenceDenial.QUOTE_ABSENT]


def test_an_empty_quote_is_rejected() -> None:
    with pytest.raises(EvidenceRejected) as excinfo:
        verify_quote(EVENTS, seqs=[1, 2], quote="   ")

    assert _reasons(excinfo) == [EvidenceDenial.QUOTE_EMPTY]


def test_a_quote_shorter_than_the_floor_is_rejected() -> None:
    """`3 passed` 这种片段能在任何测试输出里命中——放行它等于校验总能通过。"""
    with pytest.raises(EvidenceRejected) as excinfo:
        verify_quote(EVENTS, seqs=[2], quote="ok")

    assert _reasons(excinfo) == [EvidenceDenial.QUOTE_TOO_SHORT]
    assert QUOTE_MIN_CHARS > 2


def test_a_quote_longer_than_the_ceiling_is_rejected() -> None:
    with pytest.raises(EvidenceRejected) as excinfo:
        verify_quote(EVENTS, seqs=[2], quote="x" * (QUOTE_MAX_CHARS + 1))

    assert _reasons(excinfo) == [EvidenceDenial.QUOTE_TOO_LONG]


def test_a_missing_seq_is_reported_before_the_quote_is_checked() -> None:
    """seq 不存在时先报它：这时候说"原文找不到"会把真正的原因埋掉。"""
    with pytest.raises(EvidenceRejected) as excinfo:
        verify_quote(EVENTS, seqs=[2, 99], quote="3 passed in 0.12s")

    assert _reasons(excinfo) == [EvidenceDenial.SEQ_MISSING]
    assert "99" in str(excinfo.value)


def test_no_seq_at_all_is_rejected() -> None:
    with pytest.raises(EvidenceRejected) as excinfo:
        verify_quote(EVENTS, seqs=[], quote="3 passed in 0.12s")

    assert _reasons(excinfo) == [EvidenceDenial.NO_SEQ]


def test_all_problems_are_reported_at_once() -> None:
    """一次报全：只报第一条的话，模型改一处再被拒一次，一次提炼要白跑好几遍。"""
    with pytest.raises(EvidenceRejected) as excinfo:
        verify_quote(EVENTS, seqs=[99], quote="ok")

    assert set(_reasons(excinfo)) == {
        EvidenceDenial.QUOTE_TOO_SHORT,
        EvidenceDenial.SEQ_MISSING,
    }


def test_rejection_does_not_leak_the_session_content() -> None:
    """错误文本会被模型读到：只说明原因，不把会话正文抄回去。"""
    with pytest.raises(EvidenceRejected) as excinfo:
        verify_quote(EVENTS, seqs=[2], quote="完全不相关的一句话")

    message = str(excinfo.value)
    assert "collected 3 items" not in message
    assert "先清一下缓存" not in message


def test_passing_the_quote_check_does_not_claim_the_conclusion_is_right() -> None:
    """引用为真、结论无关：这道校验**会放行**。

    这不是漏洞而是边界。字符串命中只能证明"这句话在那里出现过"。把它当成"结论被
    验证过"，正是这次要防的误读——所以这条用例把"会放行"本身钉下来，免得后来的人
    以为它验过语义。
    """
    verified = verify_quote(EVENTS, seqs=[2], quote="3 passed in 0.12s")

    assert verified.seqs == (2,)
    # 结论与这句引用毫无关系，但校验没有、也不该有意见。
    assert "语义" not in normalize_quote("3 passed in 0.12s")


# ------------------------------------------------------------------ 事件文本


def test_event_text_covers_both_data_and_message_payload() -> None:
    """参数在 `data`、正文在载荷：只取一边会造成误拒。"""
    assert "pytest" in event_text(EVENTS[0])  # 参数
    assert "3 passed" in event_text(EVENTS[1])  # 结果正文


def test_event_text_keeps_chinese_unescaped() -> None:
    """`canonical_json` 必须 `ensure_ascii=False`：转义之后中文摘录永远核不上。"""
    assert "跑测试前先清一下缓存" in event_text(EVENTS[2])


def test_a_corrupt_payload_does_not_crash_the_reader() -> None:
    """坏载荷只让"这一条没有正文"，不该让整次写入崩掉。"""
    broken = _event(9, SessionEventType.TOOL_RESULT, message={"nonsense": True})

    assert event_text(broken)  # `data` 那一半仍然给出


# ------------------------------------------------------------------ 装配


class _Reader:
    """最小的 `JsonlStore` 替身：只实现校验要用的两个方法。"""

    def __init__(
        self,
        sessions: dict[str, list[SessionEvent]],
        *,
        parent: str | None = None,
        broken: bool = False,
    ) -> None:
        self._sessions = sessions
        self._parent = parent
        self._broken = broken

    async def load(self, session_id: SessionId) -> list[SessionEvent]:
        if self._broken:
            raise SessionError("boom", code=ErrorCode.SESSION_CORRUPT)
        return self._sessions[str(session_id)]

    async def read_meta(self, session_id: SessionId) -> SessionMeta:
        if self._broken:
            raise SessionError("boom", code=ErrorCode.SESSION_NOT_FOUND)
        return SessionMeta(
            session_id=session_id,
            created=TS,
            parent_session=self._parent,
        )


async def test_self_scope_reads_the_current_session() -> None:
    reader = _Reader({"s1": EVENTS})

    verified = await verify_quote_in(
        reader, session_id="s1", seqs=[2], quote="3 passed in 0.12s", scope="self"
    )

    assert verified.seqs == (2,)


async def test_parent_scope_reads_the_parent_session() -> None:
    """子会话的引用指向父会话：找错日志的症状是"一条真经验被拒，理由说原文找不到"。"""
    reader = _Reader({"s_parent": EVENTS, "s_child": []}, parent="s_parent")

    verified = await verify_quote_in(
        reader, session_id="s_child", seqs=[2], quote="3 passed", scope="parent"
    )

    assert verified.seqs == (2,)


async def test_parent_scope_without_a_parent_is_rejected() -> None:
    reader = _Reader({"s_child": EVENTS})

    with pytest.raises(EvidenceRejected) as excinfo:
        await verify_quote_in(
            reader, session_id="s_child", seqs=[2], quote="3 passed", scope="parent"
        )

    assert "父会话" in str(excinfo.value)


async def test_an_unreadable_log_is_reported_without_a_path() -> None:
    reader = _Reader({}, broken=True)

    with pytest.raises(EvidenceRejected) as excinfo:
        await verify_quote_in(reader, session_id="s1", seqs=[2], quote="3 passed", scope="self")

    message = str(excinfo.value)
    assert "无法读取" in message
    assert "sessions" not in message and ":\\" not in message


async def test_the_verifier_port_raises_value_error() -> None:
    """端口约定是 `ValueError`：记忆层不需要 import 这个异常类型。"""
    verifier = build_evidence_verifier(_Reader({"s1": EVENTS}))

    with pytest.raises(ValueError):
        await verifier(session_id="s1", seqs=[2], quote="完全不存在的一句话")


def test_the_scope_is_the_same_shape_as_the_origin_scope() -> None:
    """两个校验器必须能拿到同一个 scope 值，否则装配侧会写错其中一处。"""
    assert set(OriginScope.__args__) == {"self", "parent"}  # type: ignore[attr-defined]
