"""Turn / Step 生命周期：一轮对话的边界、结束原因、聚合用量。

对应 DeepSeek Harness 的 packages/core/agent-loop/src/agent.ts：

    turn()   外层循环 —— 一个 turn 里可以有多个 step
    step()   内层 —— 一次模型请求 + 它触发的工具批次

为什么必须把这个边界显式化？三个理由，每个都对应一个会静默出错的地方：

1. **没有边界就算不出"这一轮花了多少"**。
   usage 是一条条挂在 assistant 消息上的，要回答"这轮花了多少钱"，
   必须先知道"这一轮"是哪一段。区间是聚合的前提。

2. **没有结束原因就分不清"答完了"和"被掐断了"**。
   我们原来 max_steps 用尽时 `return "达到最大步数，停止"`——一个字符串，
   和模型正常回答毫无区别。日志里也没有任何痕迹。
   于是"这轮为什么没干完"这个问题，事后永远查不出来。

3. **中断、输入排队、持久化恢复都要知道边界在哪**。
   cancel 需要检查点，inbox 需要"这一轮还没收尾"这个状态，
   resume 需要知道"日志最后停在哪一轮的哪一步"。

一个容易误解的点：**max-steps 不是 dsh 的取值**。
dsh 的 agent-loop 里没有 max steps（靠"模型不调工具 + inbox 空"退出），
防死循环交给可取消性。max-steps 是我们自己加的工程保护，所以也由我们
自己负责说清楚"这一轮是被这个保护截断的"。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Optional

from .llm.base import TokenUsage


class TurnEndKind(str, Enum):
    """一轮对话（turn）是怎么结束的。

    取值比对着 Harness 的 TurnEndReason（见 acp/codec.ts 的映射表），
    唯一多出来的是 MAX_STEPS —— 那是我们自己的上限，dsh 没有。
    """

    COMPLETED = "completed"
    """模型不再请求工具，正常说完。**这是唯一的成功态**。"""

    MAX_STEPS = "max-steps"
    """撞上 max_steps 上限。这一轮没干完，但循环没有出错。"""

    MAX_TOKENS = "max-tokens"
    """输出被 token 上限截断（provider 报 finish_reason=length）。
    注意这是"模型想继续说但被切了"，不是"模型说完了"。"""

    BLOCKED = "blocked"
    """pre-step 阶段被拒绝，一个模型请求都没发出去。
    预留：我们目前只有压缩这一种 pre-step，它不会拒绝；dsh 有权限插件会。"""

    ABORTED = "aborted"
    """被取消。reason 记录是谁取消的：user / parent / disposed / hook。
    与 INTERRUPTED 的区别：aborted 是**有人在运行时主动叫停**（进程还活着，
    能立刻收尾）；interrupted 是**进程死了**，只能靠恢复时补写收尾记录。"""

    INTERRUPTED = "interrupted"
    """进程在轮次中途消失（崩溃/断电/被杀），日志里留下没有 turn/end 的悬空轮次。

    这个取值**只由恢复路径产生**，运行时的 Agent 永远不会写它。
    Phase 11 当时用 max-steps 顶了这个位置，那是错的：
    "撞上步数上限"和"进程没了"是两件完全不同的事——前者模型还在、
    上下文完整，后者可能留下已执行但未记录结果的工具调用。
    混成一个取值，恢复逻辑就分不清"要不要按未知副作用处理"。

    对应 Harness `repair.ts` 的 `OpenTurnCloseCause = {kind:'interrupted'}`。
    """

    ERROR = "error"
    """循环里抛了异常。failure 记录异常摘要，原异常继续向上传播。"""


@dataclass(frozen=True)
class TurnEnd:
    """一轮的结束事实。frozen：写进日志后不可改（append-only 的约束）。

    reason / failure / detail 是三个不同层次的信息，不要混：
        reason   谁发起的取消（"user"）—— 因果
        failure  异常的类型与消息（"LLMError: 429 ..."）—— 诊断
        detail   人类可读的补充（"上限 6 步"）—— 说明
    """

    kind: TurnEndKind
    reason: Optional[str] = None
    failure: Optional[str] = None
    detail: Optional[str] = None

    def to_payload(self) -> dict[str, Any]:
        """转成可以写进日志、可以 JSON 序列化的纯字典。

        刻意丢掉 None 字段：日志里出现 `"reason": null` 会让人以为
        "有 reason 但为空"，而不是"没有这个概念"。两者语义不同。
        """
        payload: dict[str, Any] = {"kind": self.kind.value}
        if self.reason is not None:
            payload["reason"] = self.reason
        if self.failure is not None:
            payload["failure"] = self.failure
        if self.detail is not None:
            payload["detail"] = self.detail
        return payload

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "TurnEnd":
        return cls(
            kind=TurnEndKind(payload["kind"]),
            reason=payload.get("reason"),
            failure=payload.get("failure"),
            detail=payload.get("detail"),
        )

    @property
    def ok(self) -> bool:
        """这一轮算不算"顺利说完"。只有 COMPLETED 算。

        为什么不把 MAX_TOKENS 也算 ok：模型被切在半句话上，
        调用方如果按"成功"处理，就会把一个残句当成结论交付出去。
        """
        return self.kind is TurnEndKind.COMPLETED


def sticky_merge(current: Optional[TurnEnd], later: TurnEnd) -> TurnEnd:
    """合并"已记录的结束原因"与"本步刚发现的结束原因"。

    max-tokens 是**粘性**的（Harness 原注释：once any step hits the ceiling,
    later steps that complete normally must not downgrade the turn outcome）。

    为什么需要粘性：一步撞了输出上限之后，模型仍可能继续调工具、后续步正常收尾。
    如果让后一步的 completed 覆盖它，日志会声称"这轮一切正常"，
    而实际上有一次回答被截断了 —— 那是不可恢复的信息丢失，不该被掩盖。
    """
    if current is not None and current.kind is TurnEndKind.MAX_TOKENS:
        return current
    return later


@dataclass(frozen=True)
class TurnUsage:
    """一轮内部的用量聚合。

    为什么按 turn 聚合而不是只按 step：用户关心的是"我这次提问花了多少"，
    而一次提问可能触发 5 次模型请求（每次工具往返都要再问一遍）。
    逐 step 的数字回答不了这个问题。
    """

    tokens: TokenUsage = field(default_factory=TokenUsage)
    steps: int = 0
    """贡献过用量的 assistant 消息条数 —— 也就是这一轮真实发了几次模型请求。"""

    def total(self) -> int:
        return self.tokens.total()

    def to_payload(self) -> dict[str, Any]:
        return {
            "input_tokens": self.tokens.input_tokens,
            "output_tokens": self.tokens.output_tokens,
            "cache_read_tokens": self.tokens.cache_read_tokens,
            "cache_write_tokens": self.tokens.cache_write_tokens,
            "reasoning_tokens": self.tokens.reasoning_tokens,
            "total": self.tokens.total(),
            "steps": self.steps,
        }


def accumulate_turn_usage(usages: Iterable[Optional[TokenUsage]], steps: int) -> TurnUsage:
    """把若干次调用的 usage 加起来。

    没带 usage 的调用（mock、或 provider 没报）不计入 token，但仍然计入 steps
    —— "发了几次请求"和"报了多少 token"是两件事，不能因为后者缺失就把前者也算丢。
    """
    total = TokenUsage()
    for usage in usages:
        if usage is None:
            continue
        total = TokenUsage(
            input_tokens=total.input_tokens + usage.input_tokens,
            output_tokens=total.output_tokens + usage.output_tokens,
            cache_read_tokens=total.cache_read_tokens + usage.cache_read_tokens,
            cache_write_tokens=total.cache_write_tokens + usage.cache_write_tokens,
            # reasoning 已经包含在 output 里，这里只是单独留一份可观测值，
            # 不参与 total()，所以相加也不会重复计价。
            reasoning_tokens=total.reasoning_tokens + usage.reasoning_tokens,
        )
    return TurnUsage(tokens=total, steps=steps)


def classify_finish(finish_reason: Optional[str]) -> TurnEnd:
    """把 provider 的 finish_reason 翻译成本步的结束原因。

    只关心一件事：`length` 意味着**模型还想说，但被输出上限切断了**。
    这和 `stop`（说完了）在语义上完全不同，但两者的 content 都是合法字符串，
    肉眼分不出来。finish_reason 是唯一能区分它们的证据。

    为什么 content_filter 不单列：它是"被拦"不是"被切"，
    目前按 completed 处理并在日志里保留原始 finish_reason 供审计；
    等真的需要按拦截做策略（重试/告知用户）时再加取值。
    """
    if finish_reason == "length":
        return TurnEnd(
            TurnEndKind.MAX_TOKENS,
            detail="provider 报 finish_reason=length（输出被 max_tokens 截断）",
        )
    return TurnEnd(TurnEndKind.COMPLETED)


class TurnTruncated(RuntimeError):
    """max_steps 用尽 —— 这一轮没做完。

    为什么是异常而不是返回值：
        返回值只能表达"内容"，表达不了"这条内容是不是结论"。
        抛异常是让调用方**必须**显式处理：要么加大预算重跑，
        要么把 content 当作"未完成的进展"展示，而不是当作答案。

    为什么不是所有结束原因都抛异常：
        completed 正常返回；max-tokens 仍然是模型说完了一段（只是被切），
        交回内容 + 结束原因让调用方自己判断；error/aborted 由原异常传播，
        不需要再包一层。只有"循环被自己的保护掐断"这件事，
        在类型系统里没有别的表达方式。
    """

    def __init__(self, turn: int, max_steps: int, content: str) -> None:
        self.turn = turn
        self.max_steps = max_steps
        self.content = content
        tail = content.strip()
        hint = f"最后一次输出：{tail[:80]}" if tail else "最后一步仍在请求工具，没有产出文本"
        super().__init__(f"第 {turn} 轮达到最大步数 {max_steps}，本轮未完成（{hint}）")
