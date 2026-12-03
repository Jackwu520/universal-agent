"""Context：把"模型这一步看到什么"变成显式对象。

对应 DeepSeek Harness：
- packages/core/system-prompt/src/index.ts 的 SystemPrompt.assemble() → PromptAssembly
- packages/core/agent-loop/src/runtime-context.ts 的运行时上下文注入

核心区别（这是本阶段要理解的重点）：
    Session = 事实记录（发生了什么，持续累积，不该被改写）
    Context = 组装出来的视图（此刻模型需要知道什么，每步重新生成）

Harness 里 Context 不是单一模块，而是散落在 system-prompt / runtime-context /
agent.inject() / packages/context/* 里。我们把它收拢成一个最小的 build()，
故意简单：没有 section 排序、变量、token 预算，只有一个清楚的组装动作。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from ..llm.base import Message


@dataclass
class Context:
    """一次模型调用的输入全貌：消息列表 + 工具描述。

    它不是存储，是快照。每次 build() 都生成新的 Context，
    而 Session（记录）保持不变。
    """

    messages: list[Message]
    tools: list[dict[str, Any]] = field(default_factory=list)


class ContextBuilder:
    """把 系统指令 + 会话记录 + 工具描述 + 运行时提示 组装成 Context。

    system_prompt 放在构建器里而不是 Session 里：它是固定的规则，
    不是"发生过的事实"。这正是 Harness 把 system/message 与
    user/message 分开管理的原因。
    """

    def __init__(self, system_prompt: str) -> None:
        self.system_prompt = system_prompt

    def build(
        self,
        session: list[Message],
        tool_specs: list[dict[str, Any]],
        runtime_notes: Optional[list[str]] = None,
    ) -> Context:
        """组装一次模型调用的输入。不修改 session。

        runtime_notes 是"此刻才知道的信息"（时间、权限、当前状态等），
        注入到视图里但不写进记录——对应 Harness 的 runtime-context 投影。

        **为什么必须放在末尾，而不是 system 之后**（这条改过一版）：

        放进历史中间，等于在字节流中间插一段每轮都在变的内容。
        模型那边的前缀缓存会在这一条就断掉，后面的全部历史
        （往往几万 token）每轮重新计费。放在末尾则不同：
        它后面没有内容，变了也不会让任何已有的字节失效。

            第 1 步：[sys, m1, m2, notes(10:01)]
            第 2 步：[sys, m1, m2, a1, t1, notes(10:02)]
                      └──── 前缀完全相同，只有尾部新增 ────┘

        代价是：历史末尾会短暂出现一条 user 消息跟在 tool 结果后面。
        这对 provider 是合法的（tool → user 是允许的下一轮），
        而且因为 Context 是每步重建的，它不会在日志里堆积。
        """
        messages = [Message(role="system", content=self.system_prompt)]
        messages.extend(session)  # 复制引用即可：Message 本身不再被修改

        for note in runtime_notes or []:
            messages.append(Message(role="user", content=f"[运行时上下文] {note}"))
        return Context(messages=messages, tools=list(tool_specs))
