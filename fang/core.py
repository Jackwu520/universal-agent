"""Agent Core：最小 Agent Loop。

对应 DeepSeek Harness 的 packages/core/agent-loop/src/agent.ts 中：
kick() → turn() → step() 的循环。

Harness 的真实流程（简化后）：
    step():
        准备请求 → 调 LLM → 得到 assistant 消息
        如果消息里有 tool_call → tools.execute() → 把 tool/result 写入 Session
        → 再跑一次模型（因为模型现在看到了工具结果）
        如果没有 tool_call → 结束

我们的 run() 就是这个循环的最小版：
    while 未结束:
        调 LLM → 追加 assistant 消息
        若有 tool_calls → 逐个执行 → 追加 tool 消息 → continue（再问模型）
        若无 tool_calls → 返回最终答案

关键理解：循环的价值不是"重复请求"，而是每次继续时模型看到的信息变了。
工具结果成为新的消息进入 messages，所以下一次 LLM 调用是基于结果的继续推理。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .context import ContextBuilder
from .llm import LLM, Message
from .tools import ToolExecutor, ToolRegistry


@dataclass
class Agent:
    """一个 Agent = LLM + 工具 + 会话历史 + 循环上限。

    Core 里没有任何 Home / Mobile / 设备概念——它只知道 LLM 和 Tool。
    """

    llm: LLM
    registry: ToolRegistry
    max_steps: int = 6
    system_prompt: str = "你是一个有帮助的助手。"
    session: list[Message] = field(default_factory=list)
    context_builder: ContextBuilder | None = None

    def __post_init__(self) -> None:
        # Session 不再存 system 消息；system 由 ContextBuilder 在每次 build 时注入
        if self.context_builder is None:
            self.context_builder = ContextBuilder(self.system_prompt)

    def run(self, user_input: str) -> str:
        """跑一个 Turn：从用户输入到最终回答。"""
        self.session.append(Message(role="user", content=user_input))
        executor = ToolExecutor(self.registry)

        for step in range(1, self.max_steps + 1):
            # 1. 组装 Context（每步重新生成），再调 LLM
            #    Context = system + runtime notes + session + tool specs 的视图
            #    Session = 事实记录，这里只是被读取，不被改写
            assert self.context_builder is not None
            context = self.context_builder.build(self.session, self.registry.specs())
            response = self.llm.chat(context.messages, context.tools)

            # 2. 模型的回复写入会话
            self.session.append(
                Message(
                    role="assistant",
                    content=response.content,
                    tool_calls=response.tool_calls,
                )
            )

            # 3. 没有工具调用 → 这就是最终答案，Turn 结束
            if not response.tool_calls:
                return response.content

            # 4. 有工具调用 → 执行，结果写回会话，然后继续下一 step
            for call in response.tool_calls:
                result = executor.execute(call)
                self.session.append(
                    Message(
                        role="tool",
                        content=result.content,
                        tool_call_id=call.id,
                    )
                )

        return "达到最大步数，停止（防止无限循环）。"
