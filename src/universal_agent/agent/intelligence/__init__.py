"""智能与认知：模型接入、路由、提示词。

依赖方向：只依赖 `agent/kernel`。它**不知道**会话、工具、世界的存在——
一个 provider 适配器不该知道调用它的是 Agent 还是批量评测脚本。

    contracts/   模型契约：消息形状、adapter、折叠、计量
    providers/   各供应商适配器（openai / deepseek / qwen / ollama）
    routing/     模型路由与重试
    prompting/   提示词装配：IDENTITY / RULES / ContextSource
    reasoning/   推理策略 —— 预留
    planning/    规划策略 —— 预留
"""

from __future__ import annotations
