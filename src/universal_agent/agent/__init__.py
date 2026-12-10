"""第二层：**智能体本体**。

这一层开始出现"轮次""工具""记忆""扩展"这些概念，但仍然不知道自己在哪个产品里
跑——它不 import `app/` 任何一个包。命令行的 agent 和桌面端的 agent 是同一个
`runtime.Agent`。

目录顺序就是依赖顺序：

    __init__.py
    tools/           工具契约与注册表：ToolDefinition / ActionResult / 五态
    memory/          跨会话记忆（读写的是 store，不是 prompt）
    extensions/      MCP / Skill / Connector —— **Agent Core 不认识它们**
    runtime/         主循环、上下文压缩、提示词装配、事件总线

`extensions` 与 `memory` 依赖 `runtime` 的唯一原因是 `runtime.prompt.ContextSource`
——那是它们要实现的协议，不是 Agent Loop 本身。反向绝不依赖（`test_layering.py`
有专门守卫）。

见 `docs/MAP.md` 查"改 X 动哪里"。
"""
