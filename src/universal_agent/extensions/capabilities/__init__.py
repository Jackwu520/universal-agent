"""智能体能做什么：工具运行时、内置工具、技能。

依赖方向：`kernel` / `intelligence` / `security` / `infrastructure`。
不能 import `context` / `runtime`——工具不该知道 Agent 怎么跑。

    tools/definitions/  工具定义 + 内置工具（files / shell / goal / todo / task）+ 图表工具
    tools/registry/     注册表：按名字查找、按子集裁剪
    tools/executor/     校验 → 权限 → 执行 → 归一化；超长结果落盘（spill）
    skills/             Skill（可被激活的指令包）· 模型自己装技能
    workflows/          固定或半固定工作流  —— 预留，当前无实现
    registry/           能力发现与注册总表  —— 预留
    discovery/          能力搜索与匹配      —— 预留
"""
