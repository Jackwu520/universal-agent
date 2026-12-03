# Universal Agent

一个用 Python 从零构建的通用智能体运行时：**日志即事实、驱动是状态机、能力皆接缝**。

不是 ReAct 循环的演示，而是可长期运行、可扩展、可部署的 Agent Runtime。

> 架构思想参考 DeepSeek Harness（TypeScript / Cordis），实现为等价的 Python 运行时——
> 保留机制，不做逐行翻译。详见 [`ARCHITECTURE.md`](ARCHITECTURE.md)。

---

## 现在处于什么阶段

**Phase 3 完成：内核可用、能连真实模型、会话可持久化与崩溃修复。**
Agent Loop 还没写，所以它现在还不是一个能对话的 Agent——这是 Roadmap 的顺序，不是遗漏。
进度以 [`PROJECT_STATE.md`](PROJECT_STATE.md) 为准。

```
kernel/   错误族 · 取消令牌 · 事件总线 · 服务容器 · 时钟 · 标识
llm/      7 种流 chunk · 折叠器 · OpenAI 兼容 SSE · 注册表 · 重试 · 记账
session/  事件信封 · JSONL 存储 · surface 折叠 · 崩溃修复 · 投影
```

## 快速开始

```bash
.venv/Scripts/python -m pytest                 # 85 例，不碰网络
.venv/Scripts/python -m pytest -m live        # 1 例真实模型冒烟（需 .env）
.venv/Scripts/python -m ruff check src tests
.venv/Scripts/python -m mypy src/universal_agent
```

环境：**Python ≥ 3.12**（D-005：PEP 695 命名递归类型）。当前开发环境 3.13.14。

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"
# 凭据放仓库根 .env（已 gitignore）：UA_LLM_BASE_URL / UA_LLM_API_KEY / UA_LLM_MODEL ...
```

Phase 7 之后才有可交互入口：

```bash
ua run "把这个仓库的测试跑一遍，失败的修掉"
ua chat
ua session list
```

## 已经能被验证的行为

| 能力 | 怎么证明 |
|---|---|
| 流式折叠（7 chunk → 消息） | `test_llm_fold.py`：参数增量拼装、max_tokens 丢弃半截工具调用 |
| OpenAI 兼容 SSE | `test_openai_compat.py`：MockTransport 喂真实字节流，5 种 finish |
| 真实网关 | `pytest -m live`：流式 + 黏性 session header + usage 记账 |
| 重试可观测 | `test_llm_retry.py`：只在零 chunk 时重试，退避可取消 |
| 日志即事实 | `test_session.py`：重放后 surface 完全一致；replace 遮蔽但保留事件 |
| 崩溃可恢复 | `test_recovery.py`：torn tail 截断、未知类型 fail-closed、synthetic tool_result |
| 分层不腐化 | `test_layering.py`：AST 扫反向 import（扫描器自身也有测试） |

## 设计底线

1. 不用一个 `while True: llm(...)` 冒充 Agent Runtime。
2. 不用 `messages: list` 冒充 Session。
3. 不允许工具内部自己判断"要不要问用户"——审批只在 `policy/` 一处。
4. 不允许 `pass` / `TODO` / `NotImplementedError` 混进交付代码；做不到就写进 `TODO.md` 并说明临时方案。
5. 换模型、换沙箱、接 MCP、接设备，都不改 Agent Core。

## 文档地图

| 文件 | 内容 |
|---|---|
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | 系统形状：第一性原理、契约、时序、不变量 |
| [`ROADMAP.md`](ROADMAP.md) | 22 个 Phase 与每阶段的验收门 |
| [`PROJECT_STATE.md`](PROJECT_STATE.md) | 做到哪了、下一步、如何恢复上下文 |
| [`DECISIONS.md`](DECISIONS.md) | 已确认决策 + 已决 ADR（每条都写"否决了什么"） |
| [`TODO.md`](TODO.md) | 刻意未实现的东西与临时方案 |
| [`CHANGELOG.md`](CHANGELOG.md) | 变更记录 |
| `docs/research/` | 对 DSH 的源码级研究 |
