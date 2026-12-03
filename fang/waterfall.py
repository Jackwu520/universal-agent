"""Waterfall：洋葱式中间件链。

对应 DeepSeek Harness 的 `ctx.waterfall(...)`（Cordis 的 waterfall 事件派发）。
Harness 的工具流水线、请求构造、压缩都用它做"可插拔策略"：

    waterfall(stages, value, terminal)

语义只有三条，但每条都会影响正确性：

1. **同一个 value 贯穿所有 stage**：stage 拿到的不是"上一步的返回值"，
   而是最初那份上下文。所以中间件不能靠返回值传递数据，只能就地修改
   上下文，或者调用 next() 后处理它的返回值。
2. **调用 next() 才继续**：不调 next() 直接返回，就是**否决**。
   这是所有 guard/deny/缓存短路机制的实现方式——不是抛异常，而是
   正常返回一个决定。
3. **next() 只能调用一次**：调用两次等于把下游执行两遍（工具会被执行两次），
   Koa 系框架一律禁止；违反是编程错误，必须立刻报错而不是静默。

和"责任链模式"的区别：责任链是"谁处理谁返回"，waterfall 是
"每层都能包裹下游"——所以它能实现超时、重试、计时、结果改写这类
需要在调用前后都插一脚的逻辑。
"""

from __future__ import annotations

from typing import Callable, Sequence, TypeVar

T = TypeVar("T")
R = TypeVar("R")

Next = Callable[[], R]
Stage = Callable[[T, Next], R]


def run_waterfall(stages:Sequence[Stage[T,R]],value:T,terminal:Callable[[T],R])->R:
    """依次执行 stages，最后一层调用 terminal。

    空 stages 时直接调用 terminal——这就是 Harness 里
    `() => allow` 那个默认终点的等价物：没有任何策略时，默认放行。
    """
    def invoke(index:int)->R:
        if index>=len(stages):
            return terminal(value)

        called=False

        def next_step()->R:
            nonlocal called
            if called:
                # 双调用会让工具执行两次、审批弹两次——必须在这里炸掉
                raise RuntimeError("waterfall: next() 只能调用一次")
            called=True
            return invoke(index+1)

        return stages[index](value,next_step)

    return invoke(0)




























