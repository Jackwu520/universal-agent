"""Universal Agent — 可组合、可持久化的通用智能体运行时。

顶层是 **5 个分区**，分区回答的是「这属于谁的职责」，不是依赖方向：

    agent/         智能体本体：kernel · runtime · intelligence · context
                   **不知道自己在哪个产品里跑。**
    extensions/    可拔掉的扩展：capabilities · worlds · integrations
    security/      这一步能不能做
    platform/      技术平台：plugins · services · events · configuration ·
                   infrastructure · bootstrap。**不知道「智能体」要做什么。**
    interfaces/    人和设备从哪里进来

依赖方向由 `tests/test_layering.py` 的 `RANK` 强制——坐标是**分区下的子包**，
不是分区本身：`agent/kernel` 在最底层，`platform/bootstrap` 在最高层，
中间只有 2 条登记过的逆流边。

本文件只暴露版本号。真正的入口是：
- 命令行：`python -m universal_agent`
- 装配：`universal_agent.platform.bootstrap.application.Runtime`
- 运行时：`universal_agent.agent.runtime.agent_loop.loop.Agent`
"""

from __future__ import annotations

__version__ = "0.1.0.dev1"
__all__ = ["__version__"]
