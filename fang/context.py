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

from .llm import Message

@dataclass
class Context:
    """一次模型调用的输入全貌：消息列表 + 工具描述。

    它不是存储，是快照。每次 build() 都生成新的 Context，
    而 Session（记录）保持不变。
    """
    messages:list[Message]
    tools:list[dict[str,Any]]=field(default_factory=list)


class ContextBuilder:
    """把 系统指令 + 会话记录 + 工具描述 + 运行时提示 组装成 Context。

    system_prompt 放在构建器里而不是 Session 里：它是固定的规则，
    不是"发生过的事实"。这正是 Harness 把 system/message 与
    user/message 分开管理的原因。
    """
    def __init__(self, system_prompt: str) -> None:
        self.system_prompt = system_prompt

    def build(self,
              session:list[Message],
              tool_specs:list[dict[str,Any]],
              runtime_notes:Optional[list[str]]=None,
              )->Context:
        """组装一次模型调用的输入。不修改 session。

        runtime_notes 是"此刻才知道的信息"（时间、权限、当前状态等），
        注入到视图里但不写进记录——对应 Harness 的 runtime-context 投影。
        """
        messages = [Message(role="system", content=self.system_prompt)]

        # 运行时提示插在 system 之后、历史之前：不干扰"最后一条是 tool 结果"的判断
        for note in runtime_notes or []:
            messages.append(Message(role="user", content=f"[运行时上下文] {note}"))

        messages.extend(session)  # 复制引用即可：Message 本身不再被修改
        return Context(messages=messages, tools=list(tool_specs))

