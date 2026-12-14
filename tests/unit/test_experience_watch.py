"""后台提炼调度的契约测试。

测的是六件**坏了也不会报错**的事：

1. **`off` 真的什么都不做**。它不该"跑起来然后什么都不写"——那会白花一次模型调用，
   而现象是账单比配置说得贵。
2. **`ask` 不许偷偷变 `allow`**。后台子会话没有可用的审批通道，于是 ask 的正确答案
   是"检测到、记一条、不提炼"，不是"替你批了"。
3. **单飞**。两个并发子会话会同时往同一个 `memory.jsonl` 写候选，而写入是追加——
   谁赢谁输不重要，重要的是没有人设计过这个并发。
4. **不重复**。同一个指纹只提炼一次。重复的代价不是正确性，是用户看见一堆雷同候选。
5. **不阻塞**。`after_turn` 一旦 await 子会话的一次模型调用，主会话的下一条消息就要
   等它——而它可能跑几十秒。
6. **失败不外溢**。检测抛异常、子会话崩、模型不听话，都只该是一条日志。

再加一条收尾：`close()` 必须取消在飞的那一次并等它收敛，否则 `Runtime.close()`
关掉 store 之后子会话还在往里写。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from universal_agent.agent.context.experience.signals import SignalKind, detect_signals
from universal_agent.agent.context.experience.watch import (
    ExperienceWatcher,
    ExtractHook,
    ExtractTask,
)
from universal_agent.agent.context.session.events import (
    SessionEvent,
    SessionEventType,
    message_payload,
)
from universal_agent.agent.intelligence.contracts.types import TextBlock, ToolResultMessage
from universal_agent.agent.kernel.types.cancel import CancelCause, CancelToken
from universal_agent.agent.kernel.types.clock import FrozenClock

TS = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


# ------------------------------------------------------------------ 构造


def _event(seq: int, kind: SessionEventType, **data: object) -> SessionEvent:
    return SessionEvent(seq=seq, ts=TS, type=kind, data=dict(data))


def _turn_start(seq: int, turn: int) -> SessionEvent:
    return _event(seq, SessionEventType.TURN_START, turn=turn, permission="allow")


def _turn_end(seq: int, turn: int, reason: str = "completed") -> SessionEvent:
    return _event(seq, SessionEventType.TURN_END, turn=turn, reason=reason)


def _call(
    seq: int, call_id: str, arguments: dict[str, object], *, turn: int = 1, step: int = 0
) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.TOOL_CALL,
        tool_call_id=call_id,
        name="shell",
        arguments=arguments,
        turn=turn,
        step=step,
    )


def _result(seq: int, call_id: str, text: str, *, error: bool = False) -> SessionEvent:
    return _event(
        seq,
        SessionEventType.TOOL_RESULT,
        message=message_payload(
            ToolResultMessage(tool_call_id=call_id, content=[TextBlock(text=text)], is_error=error)
        ),
        code="TOOL_FAILED" if error else None,
    )


def _fail_then_retry(
    *, turn: int = 1, offset: int = 0, command: str = "pytest -q"
) -> list[SessionEvent]:
    """同一件事先失败、再成功——`failure_then_success` 的最小形态。

    两次调用必须**同一个动作**（工具名 + 参数一致，只有 step 不同）：`signals.py`
    按调用身份配对，换了命令行就是两件无关的事，配不上。

    指纹由"动作身份 + 错误头"算出，**不含 seq**，所以两轮里各跑一次同样的失败会得到
    同一个指纹。这正是去重要用的性质，也意味着"想造第二个信号"就得换个命令。
    """
    return [
        _turn_start(offset + 0, turn),
        _call(offset + 1, "c1", {"command": command}, turn=turn),
        _result(offset + 2, "c1", "ModuleNotFoundError", error=True),
        _call(offset + 3, "c2", {"command": command}, turn=turn, step=1),
        _result(offset + 4, "c2", "3 passed"),
        _turn_end(offset + 5, turn),
    ]


def _failure_then_later_success() -> list[SessionEvent]:
    """第 1 轮失败、第 2 轮才成功——**跨轮证据**的最小形态。

    这就是 E1-4 阶段一要修的那个场景：`detect_signals` 允许失败往回看几轮，于是
    Digest 的证据天然横跨两轮，而 `Origin.turn` 只能记一个数（锚点轮）。
    """
    return [
        _turn_start(0, 1),
        _call(1, "c1", {"command": "pytest -q"}, turn=1),
        _result(2, "c1", "ModuleNotFoundError", error=True),
        _turn_end(3, 1),
        _turn_start(4, 2),
        _call(5, "c2", {"command": "pytest -q"}, turn=2),
        _result(6, "c2", "3 passed"),
        _turn_end(7, 2),
    ]


async def _await_started(spawn: _Spawner, count: int = 1) -> None:
    """让事件循环转到子任务真的进到 `spawn` 里。

    `create_task` 只是排个队，`after_turn` 返回时协程还没跑一行——所以"单飞"与
    "不阻塞"这两件事必须用 `running` 判断，而不是用 `spawn.started`。
    """
    for _ in range(100):
        if spawn.started >= count:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"子任务没有在 {count} 次内启动")


def _quiet(*, turn: int) -> list[SessionEvent]:
    """没有任何信号的普通一轮。"""
    return [_turn_start(0, turn), _turn_end(1, turn)]


class _Spawner:
    """记录被叫了几次、拿到了什么。`gate` 用来把一次提炼按住在飞状态。"""

    def __init__(self, *, gate: asyncio.Event | None = None, boom: Exception | None = None) -> None:
        self.tasks: list[ExtractTask] = []
        self.tokens: list[CancelToken] = []
        self.started = 0
        self.finished = 0
        self._gate = gate
        self._boom = boom

    async def __call__(self, task: ExtractTask, cancel: CancelToken) -> object:
        self.tasks.append(task)
        self.tokens.append(cancel)
        self.started += 1
        try:
            if self._gate is not None:
                await self._gate.wait()
            if self._boom is not None:
                raise self._boom
            return "ok"
        finally:
            self.finished += 1


def _watcher(
    spawn: _Spawner,
    *,
    mode: str = "allow",
    clock: FrozenClock | None = None,
    root: CancelToken | None = None,
    cooldown_s: float = 0.0,
) -> ExperienceWatcher:
    # 默认冷却 0：绝大多数用例测的是"该不该提炼"，不是"隔了多久"。冷却单独有用例。
    return ExperienceWatcher(
        ExtractHook(mode=mode, spawn=spawn, cancel=root or CancelToken()),
        clock=clock or FrozenClock(),
        cooldown_s=cooldown_s,
    )


# ------------------------------------------------------------------ 模式


async def test_off_mode_never_spawns_anything() -> None:
    """`off` 不是"跑起来但什么都不写"：连任务都不该建。"""
    spawn = _Spawner()
    watcher = _watcher(spawn, mode="off")

    watcher.after_turn(turn=1, events=_fail_then_retry())
    await watcher.wait_idle()

    assert spawn.started == 0
    assert not watcher.running


async def test_off_mode_is_still_observing_nothing_to_remember() -> None:
    """`off` 也不该把指纹记进去重表——它什么都没提炼，凭什么占一个坑。"""
    spawn = _Spawner()
    watcher = _watcher(spawn, mode="off")
    watcher.after_turn(turn=1, events=_fail_then_retry())
    await watcher.wait_idle()
    assert watcher.seen == ()


async def test_ask_mode_reports_but_does_not_extract(caplog: pytest.LogCaptureFixture) -> None:
    """`ask` 不许偷偷变 `allow`。

    后台子会话没有可用的审批通道：那一刻挂在这个请求上的审批已经收尾，弹窗没地方弹。
    自动批准就是 allow 换了个名字；起一个必被拒的审批等于 off，还要白挂几秒。
    所以这里的选择是"检测到、记一条、不提炼"——**不假装支持**。
    """
    spawn = _Spawner()
    watcher = _watcher(spawn, mode="ask")

    with caplog.at_level("INFO"):
        watcher.after_turn(turn=1, events=_fail_then_retry())
        await watcher.wait_idle()

    assert spawn.started == 0
    assert watcher.seen == ()
    assert any("ask" in record.message or "ask" in record.getMessage() for record in caplog.records)


async def test_an_unknown_mode_is_rejected_at_construction() -> None:
    """拼错的模式名不该表现为"有时候提炼、有时候不提炼"。"""
    with pytest.raises(ValueError, match="experience extract mode"):
        _watcher(_Spawner(), mode="alow")


# ------------------------------------------------------------------ 该不该提炼


async def test_allow_mode_spawns_one_task_for_a_real_signal() -> None:
    spawn = _Spawner()
    watcher = _watcher(spawn)

    watcher.after_turn(turn=1, events=_fail_then_retry())
    await watcher.wait_idle()

    assert spawn.started == 1
    task = spawn.tasks[0]
    assert task.kind == SignalKind.FAILURE_THEN_SUCCESS
    assert task.turn == 1
    # 提示词就是把材料交出去的那份：里面必须有可引用的 seq，否则模型只能猜。
    assert "可引用的 seq" in task.prompt
    assert "experience_write" in task.prompt


async def test_no_signal_means_no_child_session() -> None:
    """没有信号就不开子会话。开一个"去看看有没有经验"的会话，等于每轮烧一次模型。"""
    spawn = _Spawner()
    watcher = _watcher(spawn)

    watcher.after_turn(turn=1, events=_quiet(turn=1))
    await watcher.wait_idle()

    assert spawn.started == 0


async def test_the_same_signal_is_never_extracted_twice() -> None:
    """同一个指纹只提炼一次。重复的代价是用户看见一堆雷同候选。"""
    spawn = _Spawner()
    watcher = _watcher(spawn)
    events = _fail_then_retry()

    watcher.after_turn(turn=1, events=events)
    await watcher.wait_idle()
    assert spawn.started == 1

    watcher.after_turn(turn=1, events=events)
    await watcher.wait_idle()
    assert spawn.started == 1, "同一个信号被提炼了两次"


async def test_a_single_flight_blocks_a_second_task() -> None:
    """单飞：一个在飞的时候，第二个信号直接跳过。

    两个并发子会话会同时往同一个 `memory.jsonl` 追加候选——没有谁设计过这个并发。
    """
    gate = asyncio.Event()
    spawn = _Spawner(gate=gate)
    watcher = _watcher(spawn)

    watcher.after_turn(turn=1, events=_fail_then_retry())
    await _await_started(spawn)
    assert watcher.running
    # 第一个还卡在 gate 上，第二个必须进不来。
    watcher.after_turn(turn=2, events=[*_fail_then_retry(), *_fail_then_retry(turn=2, offset=6)])
    assert spawn.started == 1

    gate.set()
    await watcher.wait_idle()
    assert spawn.started == 1


async def test_cooldown_holds_off_a_second_signal() -> None:
    """冷却按注入的时钟算，所以测试不必真的等一分钟。"""
    clock = FrozenClock()
    spawn = _Spawner()
    watcher = _watcher(spawn, clock=clock, cooldown_s=60.0)

    watcher.after_turn(turn=1, events=_fail_then_retry())
    await watcher.wait_idle()
    assert spawn.started == 1

    # 换一个**不同的**信号（另一条命令），但时间没走：冷却挡住了。
    later = [*_fail_then_retry(), *_fail_then_retry(turn=2, offset=6, command="pytest tests -q")]
    watcher.after_turn(turn=2, events=later)
    await watcher.wait_idle()
    assert spawn.started == 1

    clock.advance(61)
    watcher.after_turn(turn=2, events=later)
    await watcher.wait_idle()
    assert spawn.started == 2


# ------------------------------------------------------------------ 不阻塞 / 不外溢


async def test_after_turn_does_not_wait_for_the_child() -> None:
    """`after_turn` 是同步方法，返回时子会话可能还在跑。"""
    gate = asyncio.Event()
    spawn = _Spawner(gate=gate)
    watcher = _watcher(spawn)

    watcher.after_turn(turn=1, events=_fail_then_retry())
    await _await_started(spawn)

    assert spawn.finished == 0, "after_turn 等到了子会话结束——主会话会被它拖住"
    assert watcher.running

    gate.set()
    await watcher.wait_idle()
    assert spawn.finished == 1


async def test_a_failing_extraction_does_not_escape(caplog: pytest.LogCaptureFixture) -> None:
    """子会话崩了只是"这次没提炼成"，不是"这一轮失败了"。"""
    spawn = _Spawner(boom=RuntimeError("model exploded"))
    watcher = _watcher(spawn)

    with caplog.at_level("WARNING"):
        watcher.after_turn(turn=1, events=_fail_then_retry())
        await watcher.wait_idle()

    assert spawn.started == 1
    assert not watcher.running
    assert any("提炼失败" in record.getMessage() for record in caplog.records)


async def test_a_detection_crash_does_not_escape(caplog: pytest.LogCaptureFixture) -> None:
    """检测阶段自己抛异常也必须被吞掉：它跑在主循环的收尾路径上。"""
    spawn = _Spawner()
    watcher = _watcher(spawn)

    with caplog.at_level("WARNING"):
        # 事件里塞一个坏到无法解析的类型：`detect_signals` 必须要么跳过、要么抛，
        # 而抛出来也不能穿出 `after_turn`。
        broken = [_turn_start(0, 1), _event(1, SessionEventType.TOOL_RESULT, message={"oops": 1})]
        watcher.after_turn(turn=1, events=broken)  # 不抛就算过
        await watcher.wait_idle()

    assert spawn.started == 0


# ------------------------------------------------------------------ 收尾


async def test_close_cancels_the_running_extraction() -> None:
    """关停要取消在飞的那一次，并等它收敛。

    只是"不等"是不够的：`Runtime.close()` 随后会关掉 store，而子会话还要写
    `turn/end`——那条事件正是恢复逻辑判断"这一轮结束没有"的依据。
    """
    gate = asyncio.Event()
    spawn = _Spawner(gate=gate)
    root = CancelToken()
    watcher = _watcher(spawn, root=root)

    watcher.after_turn(turn=1, events=_fail_then_retry())
    await _await_started(spawn)
    token = spawn.tokens[0]
    assert not token.cancelled

    gate.set()
    await watcher.close()

    assert root.cancelled and root.cause is CancelCause.DISPOSED
    # 派生令牌跟着根一起被取消：子会话由此收到取消并写下 turn/end{aborted}。
    assert token.cancelled
    assert not watcher.running


async def test_a_turn_that_lands_after_shutdown_spawns_nothing() -> None:
    """Runtime 关停后，收尾迟到的那个 turn 不该再开子会话。

    现场是这样的：请求还在流式返回，进程开始关；`Runtime.close()` 取消的是根令牌，
    它并不知道还有几个 `Agent` 活着。如果只看 `_closed`（只有 `close()` 会置位），
    这一轮就会去建一份注定立刻被取消的日志——最坏的情况是落在已经关掉的 loop 上。
    所以看**令牌**：它才是关停的唯一真相。
    """
    root = CancelToken()
    spawn = _Spawner()
    watcher = _watcher(spawn, root=root)

    # 模拟 `Runtime.close()`：只取消根令牌，没有任何人调 `watcher.close()`。
    root.cancel(CancelCause.DISPOSED, reason="runtime closing")
    watcher.after_turn(turn=1, events=_fail_then_retry())
    await watcher.wait_idle()

    assert spawn.started == 0
    assert not watcher.running
    assert watcher.seen == (), "没提炼就不该占去重坑"


async def test_close_is_idempotent_and_silent_when_idle() -> None:
    spawn = _Spawner()
    watcher = _watcher(spawn)

    await watcher.close()
    await watcher.close()

    watcher.after_turn(turn=1, events=_fail_then_retry())
    await watcher.wait_idle()
    assert spawn.started == 0, "关掉之后还在起新任务"


async def test_rebind_keeps_the_dedup_memory() -> None:
    """常驻 Agent 每条请求都换绑一次。清空去重表 = 旧信号又能再提炼一遍。"""
    spawn = _Spawner()
    watcher = _watcher(spawn)
    events = _fail_then_retry()

    watcher.after_turn(turn=1, events=events)
    await watcher.wait_idle()
    assert spawn.started == 1

    watcher.rebind(ExtractHook(mode="allow", spawn=spawn, cancel=CancelToken()))
    watcher.after_turn(turn=1, events=events)
    await watcher.wait_idle()
    assert spawn.started == 1


async def test_the_task_carries_the_digest_anchor_turn() -> None:
    """任务里的轮次就是 Digest 的锚点轮——出处校验用的是同一个数。

    两边分家的症状很具体：信号在第 2 轮检出，校验却去第 2 轮里找失败那一次（它在
    第 1 轮），于是"检测得到、来源验不过"，而两边单独看都自洽。
    """
    spawn = _Spawner()
    watcher = _watcher(spawn)

    watcher.after_turn(turn=2, events=_failure_then_later_success())
    await watcher.wait_idle()

    assert spawn.started == 1
    task = spawn.tasks[0]
    assert task.turn == 2
    # 跨轮的证据必须出现在可引用清单里（1/2 属于第 1 轮），否则模型只能引当轮，
    # 失败那一次永远进不来——而它正是这条经验的主体。
    assert "可引用的 seq" in task.prompt
    citable = task.prompt.split("可引用的 seq")[1]
    assert "1" in citable and "5" in citable


def test_the_watcher_reuses_the_lookback_of_the_detector() -> None:
    """回看宽度不许在这里另立一个数：检测口径与校验口径一分家，就会出现
    "信号检出来了，来源却验不过"。"""
    from universal_agent.agent.context.experience import origin as origin_module
    from universal_agent.agent.context.experience.signals import LOOKBACK_TURNS

    assert origin_module.ORIGIN_TURN_SPAN[SignalKind.FAILURE_THEN_SUCCESS] == LOOKBACK_TURNS
    # 其余三种按实现本来就把证据限制在当轮，给它们开窗口纯属白送。
    assert set(origin_module.ORIGIN_TURN_SPAN) == {SignalKind.FAILURE_THEN_SUCCESS}
    assert detect_signals(_quiet(turn=1), turn=1) == ()


async def test_an_evicted_fingerprint_may_be_extracted_again() -> None:
    """去重表是**有上限**的：被淘汰的指纹可以重新触发。

    这是上限的代价，也是它的定义：记忆"这条提炼过"只在相邻几十轮内有效。反过来说，
    没有上限的记忆集合就是一条会慢慢吃满内存的泄漏——而这条链路是长期常驻的。
    两边都得钉住：被淘汰的能重来，**没被淘汰的不许重来**。
    """
    spawn = _Spawner()
    watcher = ExperienceWatcher(
        ExtractHook(mode="allow", spawn=spawn, cancel=CancelToken()),
        clock=FrozenClock(),
        cooldown_s=0.0,
        seen_limit=2,
    )

    for index in range(3):
        watcher.after_turn(turn=1, events=_fail_then_retry(command=f"cmd-{index}"))
        await watcher.wait_idle()
    assert spawn.started == 3
    # cmd-0 已被挤出去，留在表里的是 cmd-1 与 cmd-2。
    assert len(watcher.seen) == 2

    # 还在表里的不许重来。
    watcher.after_turn(turn=1, events=_fail_then_retry(command="cmd-2"))
    await watcher.wait_idle()
    assert spawn.started == 3

    # 被淘汰的可以重来——上限就是"允许忘"的量化形式。
    watcher.after_turn(turn=1, events=_fail_then_retry(command="cmd-0"))
    await watcher.wait_idle()
    assert spawn.started == 4
