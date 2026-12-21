"""Universal Agent — 可组合、可持久化的通用智能体运行时。

顶层是 **25 个功能域**（R1 重组后），分区回答的是「这属于谁的职责」，不是依赖方向：

    kernel · event · session · context · memory · model · agent
                  智能体本体与内核：事件流、会话、上下文、模型接入
    task · scheduler · proactive · heartbeat
                  任务、调度与主动行为
    tool · skill · mcp · world · attachment · subagent
                  能力与外部：工具、技能、MCP、世界、子智能体
    security · notification · observability · experience
                  横切关注点：授权、通知、观测、经验提炼
    config · bootstrap
                  配置与装配（组合根）
    interfaces · integration
                  人和设备从哪里进来

依赖方向由 `tests/architecture/test_layering.py` 的 `RANK` 强制——
`kernel` 在最底层，`bootstrap` 与 `interfaces` 在最高层，
中间只有 2 条登记过的逆流边。

本文件只暴露版本号。真正的入口是：
- 命令行：`python -m universal_agent`
- 装配：`universal_agent.bootstrap.application.Runtime`
- 运行时：`universal_agent.agent.loop.Agent`
"""

from __future__ import annotations

__version__ = "0.1.0.dev1"
__all__ = ["__version__"]
