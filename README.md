# Universal Agent

一个用 Python 从零构建的通用智能体运行时：**日志即事实、驱动是状态机、能力皆接缝**。

不是 ReAct 循环的演示，而是可长期运行、可扩展、可部署的 Agent Runtime。

> 架构思想参考 DeepSeek Harness（TypeScript / Cordis），实现为等价的 Python 运行时——
> 保留机制，不做逐行翻译。详见 [`ARCHITECTURE.md`](ARCHITECTURE.md)。

---

## 现在处于什么阶段

**Phase 0（架构定稿），等待关键决策确认。** 代码尚未开始，这是刻意的：
架构没确认之前写的每一行都可能是废代码。进度以 [`PROJECT_STATE.md`](PROJECT_STATE.md) 为准。

## 文档地图

| 文件 | 内容 |
|---|---|
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | 系统形状：第一性原理、契约、时序、不变量 |
| [`ROADMAP.md`](ROADMAP.md) | 22 个 Phase 与每阶段的验收门 |
| [`PROJECT_STATE.md`](PROJECT_STATE.md) | 做到哪了、下一步、如何恢复上下文 |
| [`DECISIONS.md`](DECISIONS.md) | 已决 ADR + 待确认决策 |
| [`TODO.md`](TODO.md) | 刻意未实现的东西与临时方案 |
| [`CHANGELOG.md`](CHANGELOG.md) | 变更记录 |
| `docs/research/` | 对 DSH 的源码级研究 |

## 环境

```bash
# Python 3.11+（当前开发环境 3.13.14）
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"

# 真实模型凭据放在仓库根 .env（已 gitignore）
```

Phase 7 之后：

```bash
ua run "把这个仓库的测试跑一遍，失败的修掉"
ua chat
ua session list
```

## 设计底线

1. 不用一个 `while True: llm(...)` 冒充 Agent Runtime。
2. 不用 `messages: list` 冒充 Session。
3. 不允许工具内部自己判断"要不要问用户"——审批只在 `policy/` 一处。
4. 不允许 `pass` / `TODO` / `NotImplementedError` 混进交付代码；做不到就写进 `TODO.md` 并说明临时方案。
5. 换模型、换沙箱、接 MCP、接设备，都不改 Agent Core。
