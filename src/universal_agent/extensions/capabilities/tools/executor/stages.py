"""工具执行链的插口载荷。

`core/kernel/events.py` 的三档派发里，只有 `waterfall` 能**改值**。这三个 stage 就是
它真正的用途——在此之前它只在测试里被调过两次，能力躺在那儿没人接（见 `ENGINE_GAP` §2.2）。

顺序是刻意固定的，任何一段都不能挪：

    tools/pre-execute → policy → approval → body → 输出校验 → tools/post-execute → 落盘

`pre-execute` 必须在 **policy 之前**：沙箱钩子把 `path` 改到 jail 里之后，权限判定的
必须是改写后的那个路径。反过来（先判权限再改写）等于让钩子拥有绕过策略的能力，
而这个 bug 不会有任何症状，直到有人在 jail 外写了一次文件。

`post-execute` 必须在 **落盘之前**：它要能屏蔽（`grep` 到了密钥）和替换
（把 3MB 日志换成摘要）。落盘之后再说"其实不该给模型看"就只能改日志了。

拒绝的方式统一是**抛异常**，不是返回特殊值：`ToolError` / `AgentError` 会被映射成
带错误码的结果，其余异常按"钩子写坏了"处理。想拒绝就抛，想改就返回新载荷。
"""

from __future__ import annotations

from dataclasses import dataclass

from universal_agent.agent.intelligence.contracts.types import JsonValue, ToolCallBlock
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

EVENT_TOOL_PRE_EXECUTE = "tools/pre-execute"
EVENT_TOOL_POST_EXECUTE = "tools/post-execute"


@dataclass(frozen=True, slots=True)
class ToolCallStage:
    """`tools/pre-execute` 的载荷：一次即将执行的调用。

    `arguments` 是**可变的那一份**，也是唯一作数的那一份——`call.arguments` 保留
    模型原始吐出的内容（日志里 `tool/call` 记的就是它），钩子改的是这里。
    两者分开，是为了让"模型说了什么"和"实际跑的是什么"都能被单独回答。
    """

    call: ToolCallBlock
    definition: ToolDefinition
    ctx: ToolContext
    arguments: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class ToolResultStage:
    """`tools/post-execute` 的载荷：一次已经**执行完**的结果。

    到了这一步副作用已成事实，所以只有结果可以被改。屏蔽与替换是同一个动作
    （返回一个不同的 `outcome`），不需要两个入口：`ToolOutcome(content="已屏蔽")`
    既是屏蔽也是替换，区别只在意图里。
    """

    call: ToolCallBlock
    definition: ToolDefinition
    ctx: ToolContext
    outcome: ToolOutcome


__all__ = [
    "EVENT_TOOL_POST_EXECUTE",
    "EVENT_TOOL_PRE_EXECUTE",
    "ToolCallStage",
    "ToolResultStage",
]
