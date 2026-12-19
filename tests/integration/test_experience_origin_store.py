"""来源校验端到端：真实的会话日志、真实的装配、真实的写入。

与 `tests/unit/test_experience_origin.py` 的分工：那边守"判定规则"，这里守"去哪份日志
找"和"失败之后有没有留下东西"。后者只有把 `JsonlStore` 真的写进一个临时目录才看得见。

四件必须钉住的事：

1. **父会话只能由服务端指定**。子会话的 `parent_session` 写在 `meta.json` 里，由创建它的
   代码决定；校验时从这个字段读，于是"子会话自己声称有个更权威的父会话"在接口上表达
   不出来。
2. **父会话必须真实存在**。`meta.json` 里写一个不存在的 id 不算数——伪造一个父会话
   正是这条攻击的形状。
3. **校验失败不能留下记录**。静默写进去一条来源存疑的候选，比直接报错糟得多。
4. **拒绝信息不泄漏别的会话**。错误文本只说 seq 与事件类型，不带正文、不带路径。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from universal_agent.agent.context.experience.digest import (
    ExperienceDigest,
    ToolEvidence,
    build_digest,
)
from universal_agent.agent.context.experience.evidence import build_evidence_verifier
from universal_agent.agent.context.experience.origin import (
    OriginDenial,
    OriginRejected,
    build_origin_verifier,
    verify_digest_origin,
    verify_origin_in,
)
from universal_agent.agent.context.experience.signals import SignalKind, detect_signals
from universal_agent.agent.context.memory.providers.store import (
    MemoryStore,
    build_memory_tools,
)
from universal_agent.agent.context.session.events import SessionEventType, message_payload
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.contracts.types import (
    TextBlock,
    ToolResultMessage,
)
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import SessionId
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

START = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


# ------------------------------------------------------------------ 装配


def _store(tmp_path: Path) -> JsonlStore:
    return JsonlStore(tmp_path / "sessions")


async def _session(store: JsonlStore, session_id: str, *, parent: str | None = None) -> SessionLog:
    return await SessionLog.create(
        store,
        FrozenClock(start=START),
        session_id=SessionId(session_id),
        parent_session=parent,
    )


async def _turn(
    log: SessionLog,
    *,
    turn: int = 1,
    call_id: str = "c1",
    error: bool = False,
    text: str = "3 passed",
) -> list[int]:
    """在会话里追加一轮：turn/start → tool/call → tool/result → turn/end。

    返回**这一轮**的 seq，按顺序。写盘必须在返回前完成：校验器读的是磁盘上的日志，
    拿内存缓冲去验等于验了个没人能复核的副本。
    """
    before = len(log.events)
    log.append(SessionEventType.TURN_START, {"turn": turn, "permission": "allow"})
    log.append(
        SessionEventType.TOOL_CALL,
        {
            "tool_call_id": call_id,
            "name": "shell",
            # 参数必须一致：`failure_then_success` 用**调用身份**（工具名 + 实际参数）
            # 配对，参数差一个字就配不上了。
            "arguments": {"command": "pytest -q"},
            "turn": turn,
            "step": 0,
        },
    )
    log.append(
        SessionEventType.TOOL_RESULT,
        {
            "message": message_payload(
                ToolResultMessage(
                    tool_call_id=call_id, content=[TextBlock(text=text)], is_error=error
                )
            ),
            "code": "TOOL_FAILED" if error else None,
        },
    )
    log.append(SessionEventType.TURN_END, {"turn": turn, "reason": "completed"})
    await log.flush(durable=True)
    return [event.seq for event in log.events][before:]


async def _turn_with_one_call(log: SessionLog, *, turn: int = 1) -> list[int]:
    return await _turn(log, turn=turn)


_TURN_EVENTS = 4


async def _two_turns(log: SessionLog) -> tuple[list[int], list[int]]:
    """第 1 轮失败、第 2 轮成功，参数一模一样——跨轮配对的最小真实形状。"""
    first = await _turn(log, turn=1, call_id="c1", error=True, text="ModuleNotFoundError")
    second = await _turn(log, turn=2, call_id="c2", error=False, text="3 passed")
    return first, second


def _seqs(log: SessionLog) -> list[int]:
    """只用最后那一个 turn 的 seq（跳掉 `session/created`）。"""
    return [event.seq for event in log.events][-_TURN_EVENTS:]


def _denials(excinfo: pytest.ExceptionInfo[OriginRejected]) -> list[OriginDenial]:
    return [problem.reason for problem in excinfo.value.problems]


# ------------------------------------------------------------------ 当前会话


async def test_a_legal_origin_on_the_current_session(tmp_path: Path) -> None:
    store = _store(tmp_path)
    log = await _session(store, "s_main")
    await _turn_with_one_call(log)
    call_seq, result_seq = _seqs(log)[1:3]

    result = await verify_origin_in(store, session_id="s_main", seqs=(call_seq, result_seq), turn=1)

    assert result.origin.session_id == "s_main"
    assert result.origin.seqs == (call_seq, result_seq)
    assert result.origin.turn == 1


async def test_an_unknown_session_is_rejected(tmp_path: Path) -> None:
    """会话不存在就拒绝，并且不把 session id 写进错误文本。"""
    store = _store(tmp_path)
    with pytest.raises(OriginRejected) as err:
        await verify_origin_in(store, session_id="s_ghost", seqs=(1,), turn=1)
    assert _denials(err) == [OriginDenial.SESSION_UNKNOWN]
    assert "s_ghost" not in str(err.value)


async def test_a_seq_from_another_session_is_rejected(tmp_path: Path) -> None:
    """别人的 seq 在当前会话的日志里找不到——"引用其他会话"在结构上就过不去。

    这是"不允许仅凭 cwd/workspace/用户相同就引用其他会话"那条约束的**执行形式**：
    不是靠一条 if 拦住，而是根本没有把别人的日志读进来的路径。

    注意这条断言的形状：seq 只在**一份日志内部**有意义，两个会话都有 seq 2，但它们
    指向完全不同的事。所以这里引的是对方多出来的一轮里的 seq——它在当前会话里不存在。
    """
    store = _store(tmp_path)
    mine = await _session(store, "s_mine")
    await _turn_with_one_call(mine)
    theirs = await _session(store, "s_theirs")
    await _turn_with_one_call(theirs, turn=1)
    await _turn_with_one_call(theirs, turn=2)
    beyond_mine = _seqs(theirs)[-1]
    assert beyond_mine >= len(mine.events)

    with pytest.raises(OriginRejected) as err:
        await verify_origin_in(store, session_id="s_mine", seqs=(beyond_mine,), turn=2)
    assert _denials(err) == [OriginDenial.SEQ_MISSING]
    # 拒绝信息不泄漏对方的内容：只可能提到一个 seq 号。
    assert "3 passed" not in str(err.value)


# ------------------------------------------------------------------ 父子会话


async def test_a_child_can_cite_its_parent(tmp_path: Path) -> None:
    """后台提炼子会话引用父会话：Origin 最终指向**父会话**，不是子会话。"""
    store = _store(tmp_path)
    parent = await _session(store, "s_parent")
    await _turn_with_one_call(parent)
    child = await _session(store, "s_child", parent="s_parent")
    await _turn_with_one_call(child)

    call_seq, result_seq = _seqs(parent)[1:3]
    result = await verify_origin_in(
        store, session_id="s_child", seqs=(call_seq, result_seq), turn=1, scope="parent"
    )

    assert result.origin.session_id == "s_parent"
    assert result.origin.seqs == (call_seq, result_seq)


async def test_a_child_without_a_parent_cannot_borrow_one(tmp_path: Path) -> None:
    """没有父会话就没有可引用的对象：不许"随便挑一个会话当父会话"。"""
    store = _store(tmp_path)
    other = await _session(store, "s_other")
    await _turn_with_one_call(other)
    orphan = await _session(store, "s_orphan")

    with pytest.raises(OriginRejected) as err:
        await verify_origin_in(
            store,
            session_id="s_orphan",
            seqs=tuple(_seqs(other)[1:3]),
            turn=1,
            scope="parent",
        )
    assert _denials(err) == [OriginDenial.PARENT_UNKNOWN]
    assert len(orphan.events) == 1  # 只有 session/created，没被写进任何东西


async def test_a_forged_parent_id_is_rejected(tmp_path: Path) -> None:
    """`meta.json` 里写一个不存在的父会话不算数。

    伪造父会话正是这条攻击的形状：`parent_session` 只是一个字符串字段，写进去不报错，
    所以"只在创建时写一次"不足以保证它指向的东西真的存在——读的时候必须再查一遍。
    """
    store = _store(tmp_path)
    await _session(store, "s_child", parent="s_nonexistent")

    with pytest.raises(OriginRejected) as err:
        await verify_origin_in(store, session_id="s_child", seqs=(1,), turn=1, scope="parent")
    assert _denials(err) == [OriginDenial.SESSION_UNKNOWN]


async def test_a_child_cannot_cite_a_third_session_as_its_parent(tmp_path: Path) -> None:
    """子会话真实存在、父会话也真实存在，但两者没有关系：越权仍被挡住。

    这里的关键不是"某个 if 拦住了"，而是 `scope="parent"` 只读 `meta.parent_session`
    指向的那个会话——第三个会话从头到尾没被打开过。
    """
    store = _store(tmp_path)
    await _session(store, "s_victim")
    victim = await _session(store, "s_victim2")
    await _turn_with_one_call(victim)
    await _session(store, "s_real_parent")
    await _session(store, "s_spy", parent="s_real_parent")

    with pytest.raises(OriginRejected) as err:
        await verify_origin_in(
            store,
            session_id="s_spy",
            seqs=tuple(_seqs(victim)[1:3]),
            turn=1,
            scope="parent",
        )
    # 它读的是 `s_real_parent`（空会话），而 victim 的 seq 在那里不存在。
    assert _denials(err) == [OriginDenial.SEQ_MISSING]


# ------------------------------------------------------------------ 跨轮证据


async def _cross_turn_digest(store: JsonlStore, session_id: str) -> ExperienceDigest:
    """从磁盘读回真实事件，跑一遍信号 → Digest。

    刻意从 `store.load` 读，而不是用构造时那份 `log.events`：校验器读的是磁盘，
    用内存副本做材料等于验了一份没人能复核的东西。
    """
    events = list(await store.load(SessionId(session_id)))
    [signal] = detect_signals(events, turn=2)
    assert signal.kind is SignalKind.FAILURE_THEN_SUCCESS
    return build_digest(signal, events)


async def test_a_cross_turn_digest_verifies_on_the_real_log(tmp_path: Path) -> None:
    """真实日志上的跨轮验证：第 1 轮失败、第 2 轮成功的证据必须能过。

    这是阶段一修的那条缺陷在"落盘 + 读回"这条完整路径上的回归用例：校验器读的是
    磁盘上的日志，而不是构造它时手里那份内存副本。
    """
    store = _store(tmp_path)
    log = await _session(store, "s_main")
    first, second = await _two_turns(log)

    digest = await _cross_turn_digest(store, "s_main")
    verified = await verify_digest_origin(digest, store, session_id="s_main")

    assert verified.seqs == tuple(sorted((first[1], first[2], second[1], second[2])))
    assert verified.origin.session_id == "s_main"
    assert verified.origin.turn == 2  # 锚点：信号所在的那一轮
    assert [(item.seq, item.turn) for item in verified.evidence] == [
        (first[1], 1),
        (first[2], 1),
        (second[1], 2),
        (second[2], 2),
    ]


async def test_a_cross_turn_digest_can_cite_the_parent_but_not_a_stranger(
    tmp_path: Path,
) -> None:
    """窗口与 scope 是两件事，不能互相顶替。

    子会话拿父会话的两轮证据：通过，`Origin` 指向**父会话**。同一组 seq 若来自第三个
    会话（它也有同样形状的日志），走 `scope="parent"` 仍然只能读父会话——父会话里如果
    没有这些 seq，结果就是"不存在"，而不是"换个人问问"。
    """
    store = _store(tmp_path)
    parent = await _session(store, "s_parent")
    await _two_turns(parent)
    await _session(store, "s_child", parent="s_parent")

    digest = await _cross_turn_digest(store, "s_parent")
    verified = await verify_digest_origin(digest, store, session_id="s_child", scope="parent")
    assert verified.origin.session_id == "s_parent"

    # 一个只有一轮的"陌生人"被当成父会话：它没有第 2 轮的 seq，窗口救不了它。
    stranger = await _session(store, "s_stranger")
    await _turn(stranger, turn=1, call_id="z1")
    await _session(store, "s_probe", parent="s_stranger")

    with pytest.raises(OriginRejected) as err:
        await verify_digest_origin(digest, store, session_id="s_probe", scope="parent")
    assert OriginDenial.SEQ_MISSING in _denials(err)
    # 拒绝信息不泄漏任何会话正文。
    assert "3 passed" not in str(err.value)


async def test_a_forged_seq_in_a_cross_turn_digest_is_rejected(tmp_path: Path) -> None:
    """窗口不豁免存在性：往跨轮 digest 里塞一个不存在的 seq，整条仍然被拒。"""
    store = _store(tmp_path)
    log = await _session(store, "s_main")
    await _two_turns(log)

    digest = await _cross_turn_digest(store, "s_main")
    fabricated = ToolEvidence(
        call_seq=999,
        result_seq=1000,
        name="shell",
        turn=2,
        step=0,
        arguments_json="{}",
        arguments_truncated=False,
        outcome="ok",
    )

    with pytest.raises(OriginRejected) as err:
        await verify_digest_origin(
            replace(digest, tools=(*digest.tools, fabricated)), store, session_id="s_main"
        )

    assert _denials(err) == [OriginDenial.SEQ_MISSING]
    assert "[999, 1000]" in str(err.value)


# ------------------------------------------------------------------ 工具层


def _tools(
    memory: MemoryStore, verifier: object, evidence: object = None
) -> dict[str, ToolDefinition]:
    """装工具。`evidence` 不传时给一个恒通过的替身——这个文件守的是**出处**。

    引用校验的真实语义由 `tests/unit/test_experience_evidence.py` 与
    `test_a_quote_that_is_not_in_the_event_is_rejected` 守。
    """
    checker = evidence if evidence is not None else _pass_evidence
    return {
        tool.name: tool
        for tool in build_memory_tools(
            memory,
            verify_origin=verifier,  # type: ignore[arg-type]
            verify_evidence=checker,  # type: ignore[arg-type]
        )
    }


async def _pass_evidence(*, session_id: str, seqs: tuple[int, ...], quote: str) -> None:
    del session_id, seqs, quote


async def _call(tool: ToolDefinition, ctx: ToolContext, **kwargs: object) -> ToolOutcome:
    return await tool.handler(ctx, tool.args_model(**kwargs))


async def test_a_verified_write_lands_with_the_checked_origin(tmp_path: Path) -> None:
    sessions = _store(tmp_path)
    parent = await _session(sessions, "s_parent")
    await _turn_with_one_call(parent)
    await _session(sessions, "s_child", parent="s_parent")
    call_seq, result_seq = _seqs(parent)[1:3]

    memory = MemoryStore(tmp_path / "memory.jsonl")
    tools = _tools(
        memory,
        build_origin_verifier(sessions, scope="parent"),
        # 用**真的**引用校验器：这条用例要证明的是"两道路径在同一次装配里都通"，
        # 替身会让"scope 传错"这类错误完全看不出来。
        build_evidence_verifier(sessions, scope="parent"),
    )
    ctx = ToolContext(session_id="s_child", turn=1, step=0)

    outcome = await _call(
        tools["experience_write"],
        ctx,
        text="pytest 报错时先看是不是模块没装",
        type="pitfall",
        observed="3 passed",
        seqs=f"{call_seq},{result_seq}",
    )

    assert not outcome.is_error
    record = next(iter(memory.experiences()))
    assert record.experience is not None
    origin = record.experience.origin[0]
    # 子会话写的，出处是父会话——这是 E1 里最容易写反的一处。
    assert origin.session_id == "s_parent"
    assert origin.seqs == (call_seq, result_seq)
    assert origin.turn == 1


async def test_a_rejected_origin_leaves_no_record(tmp_path: Path) -> None:
    """校验失败必须**什么都不留**：写进一条来源存疑的候选，等用户审批时才发现就晚了。"""
    sessions = _store(tmp_path)
    log = await _session(sessions, "s_main")
    await _turn_with_one_call(log)

    memory = MemoryStore(tmp_path / "memory.jsonl")
    tools = _tools(memory, build_origin_verifier(sessions))
    ctx = ToolContext(session_id="s_main", turn=1, step=0)

    outcome = await _call(
        tools["experience_write"],
        ctx,
        text="一条来源不实的经验",
        type="solution",
        observed="3 passed",
        seqs="2,99",
    )

    assert outcome.is_error
    assert "origin rejected" in outcome.content
    assert outcome.value == {"ok": False}
    assert memory.experiences() == []


async def test_without_a_verifier_the_write_is_refused(tmp_path: Path) -> None:
    """装配漏了校验器就拒写：默认放行会把"忘了接线"这种最普通的事故变成安全漏洞。"""
    memory = MemoryStore(tmp_path / "memory.jsonl")
    tools = {tool.name: tool for tool in build_memory_tools(memory)}
    ctx = ToolContext(session_id="s_main", turn=1, step=0)

    outcome = await _call(
        tools["experience_write"],
        ctx,
        text="一条经验",
        type="solution",
        observed="3 passed",
        seqs="1,2",
    )

    assert outcome.is_error
    assert "origin verification is not configured" in outcome.content
    assert memory.experiences() == []


def test_the_model_cannot_name_a_session_or_a_turn(tmp_path: Path) -> None:
    """入参里没有 `session_id` / `turn` / `status`：模型表达不了"这条挂在哪个会话上"。"""
    memory = MemoryStore(tmp_path / "memory.jsonl")
    tools = _tools(memory, build_origin_verifier(_store(tmp_path)))
    fields = set(tools["experience_write"].args_model.model_fields)

    assert "session_id" not in fields
    assert "turn" not in fields
    assert "status" not in fields
    assert "seqs" in fields
    # 引用也必须由模型给：它不申报"我依据的是哪句原文"，校验就没有对象。
    assert "observed" in fields


async def test_a_quote_that_is_not_in_the_event_is_rejected(tmp_path: Path) -> None:
    """出处全对、原文却不在里面：这就是"引用了一个真实发生过、但与结论无关的事件"。

    这是本轮 A2 要挡的形状。拒绝必须什么都不留——一条带假引用的候选会被审核者
    当成"机器核过了"，比没有出处更糟。
    """
    sessions = _store(tmp_path)
    log = await _session(sessions, "s_main")
    await _turn_with_one_call(log)
    call_seq, result_seq = _seqs(log)[1:3]

    memory = MemoryStore(tmp_path / "memory.jsonl")
    tools = _tools(
        memory,
        build_origin_verifier(sessions),
        build_evidence_verifier(sessions),
    )
    ctx = ToolContext(session_id="s_main", turn=1, step=0)

    outcome = await _call(
        tools["experience_write"],
        ctx,
        text="pytest 之后一定要先清缓存",
        type="pitfall",
        # 日志里只有 "3 passed"，没有这句。
        observed="先清缓存再跑，否则一定失败",
        seqs=f"{call_seq},{result_seq}",
    )

    assert outcome.is_error
    assert "quote_absent" in outcome.content
    assert memory.experiences() == []


async def test_a_write_without_an_evidence_verifier_is_refused(tmp_path: Path) -> None:
    """只装了来源校验、没装引用校验：照样拒写。

    静默跳过会让 `observed` 变成一个没人看的字段，而工具说明里写着"服务端会核对"——
    对模型说的那句话不能是假的。
    """
    sessions = _store(tmp_path)
    log = await _session(sessions, "s_main")
    await _turn_with_one_call(log)
    call_seq, result_seq = _seqs(log)[1:3]

    memory = MemoryStore(tmp_path / "memory.jsonl")
    tools = {
        tool.name: tool
        for tool in build_memory_tools(memory, verify_origin=build_origin_verifier(sessions))
    }
    ctx = ToolContext(session_id="s_main", turn=1, step=0)

    outcome = await _call(
        tools["experience_write"],
        ctx,
        text="一条经验",
        type="solution",
        observed="3 passed",
        seqs=f"{call_seq},{result_seq}",
    )

    assert outcome.is_error
    assert "evidence verification is not configured" in outcome.content
    assert memory.experiences() == []


def test_the_description_says_the_quote_will_be_checked(tmp_path: Path) -> None:
    """工具说明里必须写明"服务端核对"。

    模型不知道会被核对，就不会去逐字摘——它会写一句"差不多是这样"的概括，
    然后被 `quote_absent` 拒掉。说明与拒绝理由是同一件事的两面。
    """
    memory = MemoryStore(tmp_path / "memory.jsonl")
    description = _tools(memory, build_origin_verifier(_store(tmp_path)))[
        "experience_write"
    ].description

    assert "observed" in description
    assert "逐字" in description
    # 没有原文支撑的原因要放 `inference`：描述里不点出来，它就会写进 text 当定论。
    assert "inference" in description


async def test_observation_and_inference_are_kept_apart(tmp_path: Path) -> None:
    """`observed` 是凭据，`inference` 是猜测。

    混成一个字段等于给猜测盖上"服务端核过"的章——服务端只核过前者（逐字命中），
    后者一个字都没核。所以两者分开存、分开显示，且推断永远带"未验证"。
    """
    sessions = _store(tmp_path)
    log = await _session(sessions, "s_main")
    await _turn_with_one_call(log)
    call_seq, result_seq = _seqs(log)[1:3]

    memory = MemoryStore(tmp_path / "memory.jsonl")
    tools = _tools(memory, build_origin_verifier(sessions), build_evidence_verifier(sessions))
    ctx = ToolContext(session_id="s_main", turn=1, step=0)

    outcome = await _call(
        tools["experience_write"],
        ctx,
        text="pytest 报错先看模块有没有装",
        type="pitfall",
        observed="3 passed",
        inference="大概是虚拟环境里没装全",
        seqs=f"{call_seq},{result_seq}",
    )

    assert not outcome.is_error
    record = next(iter(memory.experiences()))
    assert record.experience is not None
    assert record.experience.observed == "3 passed"
    assert record.experience.inference == "大概是虚拟环境里没装全"

    listed = await _call(tools["experience_list"], ctx, status="all")
    assert "观察：3 passed" in listed.content
    # 推断必须先被标成未验证，再出现内容——顺序反了读起来就像结论。
    assert "推断（未验证）：大概是虚拟环境里没装全" in listed.content


async def test_a_write_in_another_turn_is_rejected(tmp_path: Path) -> None:
    """seq 真实、类型也对，但属于第 1 轮而这次调用在第 2 轮：拒绝。

    否则出处会指向"另一轮里碰巧那次调用"，而复核的人从 `Origin.turn` 上看不出问题。
    """
    sessions = _store(tmp_path)
    log = await _session(sessions, "s_main")
    await _turn_with_one_call(log, turn=1)
    first_turn_call = _seqs(log)[1]

    memory = MemoryStore(tmp_path / "memory.jsonl")
    tools = _tools(memory, build_origin_verifier(sessions))
    ctx = ToolContext(session_id="s_main", turn=2, step=0)

    outcome = await _call(
        tools["experience_write"],
        ctx,
        text="跨轮引用的经验",
        type="solution",
        observed="3 passed",
        seqs=str(first_turn_call),
    )

    assert outcome.is_error
    assert "turn_mismatch" in outcome.content
    assert memory.experiences() == []


# ------------------------------------------------------------------ 历史兼容


_LEGACY_LINE = (
    '{"op": "put", "id": "m_legacy01", "text": "旧经验：先重启 adb server",'
    ' "tags": [], "created": "2026-01-02T03:04:05+00:00", "kind": "experience",'
    ' "scope": "workspace", "source": "agent", "supersedes": null,'
    ' "experience": {"type": "solution", "status": "confirmed",'
    ' "origin": [{"session_id": "s_old"}]}}'
)


async def test_a_legacy_experience_is_readable_and_not_backfilled(tmp_path: Path) -> None:
    """只有 `session_id` 的旧来源：读得出来、显示得出来、**不被补写**。

    这条守的是"不回填、不伪造验证状态"。旧记录没有 `seqs` 也没有 `turn`，那是它写下时
    的真实形态；给它补上一组空值或一个"未验证"标记，都是在用今天的语义改写昨天的数据，
    而读的人分不出哪些字段是真的。
    """
    path = tmp_path / "memory.jsonl"
    path.write_text(_LEGACY_LINE + "\n", encoding="utf-8")

    memory = MemoryStore(path)
    [record] = memory.experiences()
    assert record.experience is not None
    assert record.experience.origin[0].session_id == "s_old"
    assert record.experience.origin[0].seqs == ()
    assert record.experience.origin[0].turn is None

    tools = _tools(memory, build_origin_verifier(_store(tmp_path)))
    listed = await _call(tools["experience_list"], ToolContext("s_main", 0, 0), status="all")
    assert not listed.is_error
    assert "m_legacy01" in listed.content
    assert "会话 s_old" in listed.content

    # 读取（load → 回放）不改写文件：旧行逐字还在。
    assert path.read_text(encoding="utf-8") == _LEGACY_LINE + "\n"


async def test_main_session_origin_allows_one_prior_turn(tmp_path: Path) -> None:
    """P1-1：主会话可引用上一轮证据，但仍须至少一条证据落在本轮。"""
    sessions = _store(tmp_path)
    log = await _session(sessions, "s_main")
    first = await _turn(log, turn=1, call_id="c1", text="3 passed")
    second = await _turn(log, turn=2, call_id="c2", text="4 passed")
    seqs = (first[2], second[2])  # 两轮的 tool/result

    strict = build_origin_verifier(sessions, span=0)
    relaxed = build_origin_verifier(sessions, span=1)
    with pytest.raises(OriginRejected):
        await strict(session_id="s_main", seqs=seqs, turn=2)

    (origin,) = await relaxed(session_id="s_main", seqs=seqs, turn=2)
    assert origin.turn == 2
    assert origin.seqs == tuple(sorted(seqs))

    # 整组都来自上一轮：即便放宽一轮，也拒绝（轮次锚点不能空口兑现）。
    with pytest.raises(OriginRejected):
        await relaxed(session_id="s_main", seqs=(first[2],), turn=2)

    # 工具描述必须告诉模型"可以引用上一轮"（P1-1 的实现口径），否则模型会
    # 因描述里的"必须属于本轮"而拒绝引用，原始问题仍在。
    tools = _tools(MemoryStore(tmp_path / "memory.jsonl"), build_origin_verifier(sessions))
    seqs_desc = tools["experience_write"].args_model.model_fields["seqs"].description or ""
    assert "上一轮" in seqs_desc
    assert "至少有一条属于本轮" in seqs_desc
