"""Agent 运行时：把一个 turn 跑完的那台机器。

依赖方向：`agent/kernel` / `agent/intelligence` / `security` /
`agent/context` / `extensions/capabilities`（契约 + 执行器）。

    agent_loop/     思考—行动—验证循环，以及原地打转检测
    agent/          一个 Agent 是谁，以及人怎么插话
    task/           后台任务与子代理的句柄管理
    proactive/      主动认知决策：消费触发记录，在授权与预算内产出结构化决策
    state/          运行状态事件（对外部 UI 的唯一事实源）
    execution/      执行控制 —— 预留（真正的执行在 platform/infrastructure/execution）
    orchestration/  多步骤编排 —— 预留
    planning/       计划管理 —— 预留
"""

from __future__ import annotations
