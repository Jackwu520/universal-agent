"""模型契约：消息形状、adapter、结果折叠、用量计量。

这里是"模型是什么"的定义，不含任何供应商细节——供应商适配器在
`agent/intelligence/providers/`。分开的理由：换一家模型只该动 provider，
不该动 `StrictModel` 这种全项目都在用的基类。

    types.py    消息 / StrictModel / TextDelta / ReasoningDelta
    adapter.py  provider 的抽象形状
    fold.py     流式增量折叠成完整结果
    meter.py    token 用量记账
"""

from __future__ import annotations
