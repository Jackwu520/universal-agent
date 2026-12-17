"""后台经验提炼的调度：turn 结束之后看一眼，值得提炼就开一个子会话去写候选。

## 它是谁、不是什么

它**不是**一个新的 Agent，也不是一个常驻进程。它是 `Agent` 内部的一个小协调器：
turn 收尾时被叫一次（`after_turn`），做一次纯计算（检测信号 → 整理材料 → 拼提示词），
然后把"开子会话"这件事丢给一个装配层给的闭包，**不 await**。

分层上它在 `agent/context`（rank 5）：`agent/runtime` 向下用它，它不知道 `Agent`、
`SessionLog`、`ToolExecutor` 长什么样。子会话怎么造（用哪个模型、哪些工具、什么权限）
全是注入进来的一个回调——所以这里没有一行代码需要认识 `platform`。

## 四条不变量

1. **不阻塞**。`after_turn` 是同步方法，只做检测与建任务，从不 `await` 子会话的
   一次模型调用。主会话的下一个 turn 什么时候来，与提炼跑到哪儿无关。
2. **单飞**。同一时刻最多一个提炼任务在飞。没有这条，"每一轮都值得提炼"就等于
   每一轮都开一个会话，几个并发子会话会同时往同一个 `memory.jsonl` 写候选。
3. **不重复**。同一个信号（`fingerprint`）只提炼一次，记在一份有上限的 LRU 里。
   上限是刻意的：没有上限的记忆集合，就是一条会慢慢吃满内存的泄漏。
4. **失败不外溢**。检测抛异常、子会话崩、模型不听话——全都只落一条日志。主会话
   刚跑完的那一轮已经结束了，它不该因为"后台整理"失败而看起来像失败。

## `ask` 为什么是"不自动提炼"

`allow` 会让子会话免交互地写一条**候选**（`candidate`，用户在审核前它不生效）。
`ask` 的语义本来是"写之前问我"，但后台提炼发生在 turn 结束之后：那一刻挂在当前
请求上的审批通道已经收尾，弹窗没有地方可弹。两条退路都不能走——

- 自动批准：那就是 `allow`，只是名字换了个说法；
- 起一个必然超时被拒的审批：等于 `off`，但要白挂 300 秒、白占一个子会话。

所以 `ask` 的行为是**检测到信号、记一条日志、不提炼**。它不假装支持，也不偷偷降级
成 `allow`。真要自动化，就把配置改成 `allow`——那是一次明确的决定。

## 为什么冷却按注入的时钟

`Clock` 已经在 `Agent` 里了，而"上一次提炼是多久以前"是个时间问题。用
`clock.monotonic()` 而不是 `time.monotonic()`，测试才不必真的等一分钟：
`FrozenClock.advance()` 就够了。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from universal_agent.agent.context.experience.digest import build_digest
from universal_agent.agent.context.experience.prompt import (
    render_extract_prompt,
    render_task_end_prompt,
)
from universal_agent.agent.context.experience.signals import (
    LOOKBACK_TURNS,
    detect_signals,
)
from universal_agent.agent.context.session.events import SessionEvent
from universal_agent.agent.kernel.types.cancel import CancelCause, Cancelled, CancelToken
from universal_agent.agent.kernel.types.clock import Clock

_LOGGER = logging.getLogger(__name__)

# 合法模式。**闭集**：多一个值就多一条没测过的路径，而这条路径会花钱调模型。
MODES: frozenset[str] = frozenset({"off", "allow", "ask"})

# 两次提炼之间至少隔多久（秒）。防的不是"同一个信号重复"（那由指纹去重），而是
# "一口气好几轮都命中不同信号"——每一轮都开一个子会话，用户会看到一堆来历不明的
# 会话，而账单也跟着涨。
DEFAULT_COOLDOWN_S = 60.0

# 去掉重指纹的上限。64 条足够覆盖一次会话里的几十轮；再大也只是延长"这条提炼过"
# 的记忆，而它要防的重复发生在相邻几轮之内。
SEEN_LIMIT = 64

# 一次只处理一个信号。`detect_signals` 本来就按证据强度排序，取第一条即可——同一轮
# 命中两条时，第二条的材料通常被第一条覆盖，分开提炼会写出两条近似的经验。
MAX_SIGNALS = 1

# 关停时等子会话收敛的上限（秒）。等不到就硬取消：`close()` 是收尾路径，不能让一个
# 不检查取消的网关调用把进程退出卡住。
CLOSE_TIMEOUT_S = 5.0


@dataclass(frozen=True, slots=True)
class ExtractTask:
    """一次提炼要做什么。**纯数据**：没有任何对象引用，测试里可以直接比对。"""

    turn: int
    kind: str
    fingerprint: str
    prompt: str
    # 任务终态提炼引用跨轮证据时显式给出回看宽度；None = 按信号种类取默认表。
    span: int | None = None


# 装配层给的"开一个子会话并跑完它"的回调。第二个参数是这次提炼的取消令牌，
# 子会话的令牌由它派生——所以关停时取消根令牌就等于取消全部提炼。
ExtractSpawn = Callable[[ExtractTask, CancelToken], Awaitable[object]]


@dataclass(frozen=True, slots=True)
class ExtractHook:
    """装配层交给 `Agent` 的那一份东西：用不用、怎么用。

    `mode` 与 `spawn` 放在一起而不是分两个服务键：它们必须同时生效，分成两处注入
    迟早会出现"模式是 allow 但没有 spawn"或反过来的半装状态，而现象是空转或崩。
    """

    mode: str
    spawn: ExtractSpawn
    # 所有提炼任务共同的祖先令牌。`Runtime.close()` 取消它 → 全部子会话收到
    # `DISPOSED` → 各自写下 `turn/end{aborted}` 后退出。
    cancel: CancelToken


class ExperienceWatcher:
    """把"这一轮要不要提炼"与"怎么提炼"隔开的那个东西。

    生命周期跟着 `Agent` 走：`Agent` 建它一次，`rebind` 只换 hook（不换它），
    因为去重与冷却记的是"这个会话提炼过什么"，不属于某一次请求。
    """

    def __init__(
        self,
        hook: ExtractHook,
        *,
        clock: Clock,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        lookback_turns: int = LOOKBACK_TURNS,
        seen_limit: int = SEEN_LIMIT,
        close_timeout_s: float = CLOSE_TIMEOUT_S,
    ) -> None:
        if hook.mode not in MODES:
            # 构造期就炸：拼错的模式名不该表现为"有时候提炼、有时候不提炼"。
            raise ValueError(
                f"unknown experience extract mode {hook.mode!r}; known: {sorted(MODES)}"
            )
        self._hook = hook
        self._clock = clock
        self._cooldown_s = max(0.0, cooldown_s)
        # 回看宽度**必须**与 Origin 的窗口是同一个数，否则"检测得到、来源验不过"。
        # 默认直接取 `LOOKBACK_TURNS`，不复制常量。
        self._lookback = max(0, lookback_turns)
        self._seen_limit = max(1, seen_limit)
        self._close_timeout_s = close_timeout_s
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._last_start = float("-inf")
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    # —— 只读视图 ——

    @property
    def mode(self) -> str:
        return self._hook.mode

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def seen(self) -> tuple[str, ...]:
        """提炼过的指纹（最老到最新）。"""
        return tuple(self._seen)

    # —— 换绑 ——

    def rebind(self, hook: ExtractHook) -> None:
        """换一份 hook（权限档位、审批人、父日志都变了），**不动**去重与冷却。

        为什么不清 `_seen`：常驻 Agent 每条请求都会 `rebind` 一次。清掉就等于
        "每来一条新消息，旧信号又可以再提炼一遍"——而重复提炼的代价是一次模型调用，
        表现为用户看着一堆内容雷同的候选。
        """
        if hook.mode not in MODES:
            raise ValueError(
                f"unknown experience extract mode {hook.mode!r}; known: {sorted(MODES)}"
            )
        self._hook = hook

    # —— turn 收尾 ——

    def after_turn(self, *, turn: int, events: Sequence[SessionEvent]) -> None:
        """turn 结束之后叫一次。**同步、不抛异常、不 await**。

        `events` 是这一份会话的完整事件序列（检测要跨轮回看，只给当轮不够）。
        """
        try:
            self._dispatch(turn=turn, events=events)
        except Exception:  # 后台整理失败不该影响刚结束的那一轮
            _LOGGER.warning("experience extract: 检测阶段失败（已忽略）", exc_info=True)

    def _dispatch(self, *, turn: int, events: Sequence[SessionEvent]) -> None:
        if self._closed or self.running:
            return  # 关停中，或已经有一个在飞——单飞
        if self._hook.cancel.cancelled:
            # 根令牌已经取消 = 整个 Runtime 在关停，而这一轮是它关停前发出、
            # 收尾时姗姗来迟的那一轮。此时开的子会话会立刻收到 `DISPOSED`，
            # 白建一份日志；更糟的是它可能落在已经关掉的 loop 上。
            return
        if self._hook.mode == "off":
            # 装配层已经把 `off` 过滤掉了（连 Watcher 都不建），这里是第二道闸：
            # 装配层改了而这里没跟上时，代价是每次命中白烧一次模型调用。
            return
        task = self._detect(turn=turn, events=events)
        if task is None:
            return
        if task.fingerprint in self._seen:
            return  # 这个信号已经提炼过
        if self._hook.mode == "ask":
            # 见模块 docstring：ask 不自动提炼，也不偷偷当 allow 用。
            _LOGGER.info(
                "experience extract: 第 %d 轮命中 %s（指纹 %s），配置为 ask，需人工决定；本次不自动提炼",
                task.turn,
                task.kind,
                task.fingerprint,
            )
            return
        gap = self._clock.monotonic() - self._last_start
        if gap < self._cooldown_s:
            _LOGGER.debug(
                "experience extract: 距上次提炼仅 %.1fs（冷却 %.1fs），跳过第 %d 轮",
                gap,
                self._cooldown_s,
                task.turn,
            )
            return
        self._remember(task.fingerprint)
        self._last_start = self._clock.monotonic()
        self._task = asyncio.create_task(
            self._run(task), name=f"experience-extract:{task.fingerprint}"
        )
        self._task.add_done_callback(self._reap)

    def after_task_end(
        self,
        *,
        turn: int,
        task_id: str,
        origin: str,
        reason: str,
        span: int,
        headline: str,
        lines: Sequence[str],
        seqs: Sequence[int],
    ) -> bool:
        """任务终态（核验通过 / 用户明确结束轻量任务）后，按配置送入既有提炼流程。

        与 `after_turn` 同样同步、不抛异常、不 await；返回是否真的发起了一次提炼。
        `ask` 模式只记日志不写（后台没有弹窗可问）；取消/过期不调用本方法（不默认提炼）。
        """
        try:
            return self._dispatch_task_end(
                turn=turn,
                task_id=task_id,
                origin=origin,
                reason=reason,
                span=span,
                headline=headline,
                lines=lines,
                seqs=seqs,
            )
        except Exception:
            _LOGGER.warning("experience extract: 任务终态提炼调度失败（已忽略）", exc_info=True)
            return False

    def _dispatch_task_end(
        self,
        *,
        turn: int,
        task_id: str,
        origin: str,
        reason: str,
        span: int,
        headline: str,
        lines: Sequence[str],
        seqs: Sequence[int],
    ) -> bool:
        if self._closed or self.running or self._hook.cancel.cancelled:
            return False
        if self._hook.mode == "off":
            return False
        if not seqs:
            return False
        fingerprint = f"task:{task_id}:{turn}:{reason}"
        if fingerprint in self._seen:
            return False
        if self._hook.mode == "ask":
            _LOGGER.info(
                "experience extract: 任务 %s（%s）进入终态 %s，配置为 ask，需人工决定；本次不自动提炼",
                task_id,
                origin,
                reason,
            )
            return False
        self._remember(fingerprint)
        self._last_start = self._clock.monotonic()
        task = ExtractTask(
            turn=turn,
            kind="task_completed",
            fingerprint=fingerprint,
            prompt=render_task_end_prompt(
                headline=f"{headline}（任务 {task_id}，{origin}，终态 {reason}）",
                lines=lines,
                seqs=seqs,
            ),
            span=max(0, int(span)),
        )
        self._task = asyncio.create_task(self._run(task), name=f"experience-extract:{fingerprint}")
        self._task.add_done_callback(self._reap)
        return True

    def _detect(self, *, turn: int, events: Sequence[SessionEvent]) -> ExtractTask | None:
        """检测 + 整理材料。**纯计算**，不改任何状态。"""
        signals = detect_signals(
            events,
            turn=turn,
            lookback_turns=self._lookback,
            max_signals=MAX_SIGNALS,
        )
        if not signals:
            return None
        digest = build_digest(signals[0], events)
        return ExtractTask(
            turn=digest.turn,
            kind=digest.kind,
            fingerprint=digest.fingerprint,
            prompt=render_extract_prompt(digest),
        )

    # —— 在飞的那一次 ——

    async def _run(self, task: ExtractTask) -> None:
        # 令牌从 hook 的根派生：关停时取消根，这一次就跟着收到取消并写下 turn/end。
        token = self._hook.cancel.child()
        try:
            await self._hook.spawn(task, token)
        except asyncio.CancelledError:
            raise
        except Cancelled as exc:
            _LOGGER.info("experience extract: 第 %d 轮提炼被取消（%s）", task.turn, exc.cause)
        except Exception:
            # 子会话崩了、模型不听话、工具报错——都只是"这次没提炼成"。
            _LOGGER.warning(
                "experience extract: 第 %d 轮提炼失败（不影响主会话）", task.turn, exc_info=True
            )

    def _reap(self, task: asyncio.Task[None]) -> None:
        """任务结束时清掉引用，并取出异常。"""
        if self._task is task:
            self._task = None
        # 不取异常，asyncio 会在 GC 时打一条 "Task exception was never retrieved"，
        # 而那条日志出现在进程退出之前，看起来像别的地方出了问题。
        with contextlib.suppress(BaseException):
            task.exception()

    def _remember(self, fingerprint: str) -> None:
        self._seen[fingerprint] = None
        while len(self._seen) > self._seen_limit:
            self._seen.popitem(last=False)

    # —— 收尾 ——

    async def wait_idle(self) -> None:
        """等在飞的那一次收敛。已经在跑的不打断。"""
        task = self._task
        if task is None:
            return
        with contextlib.suppress(BaseException):
            # shield：等的人自己被取消时不要把被等的任务一起取消掉。
            await asyncio.shield(task)

    async def close(self) -> None:
        """取消在飞的提炼并等它收尾。**幂等**。

        两步走：先取消根令牌（子会话走正常取消路径，写下 `turn/end{aborted}`，
        会话日志不会留一条半开的 turn），等不到再硬取消任务（网关不响应时不能
        让 `Runtime.close()` 永远挂着）。
        """
        self._closed = True
        self._hook.cancel.cancel(CancelCause.DISPOSED, reason="experience watcher closing")
        task = self._task
        if task is None:
            return
        done, pending = await asyncio.wait({task}, timeout=self._close_timeout_s)
        del done  # 只为拿到 pending；`asyncio.wait` 没有只返回未完成的形态
        for left in pending:
            left.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


__all__ = [
    "CLOSE_TIMEOUT_S",
    "DEFAULT_COOLDOWN_S",
    "MAX_SIGNALS",
    "MODES",
    "SEEN_LIMIT",
    "ExperienceWatcher",
    "ExtractHook",
    "ExtractSpawn",
    "ExtractTask",
]
