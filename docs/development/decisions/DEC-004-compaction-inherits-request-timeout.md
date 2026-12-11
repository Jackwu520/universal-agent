# DEC-004 · 压缩摘要流继承请求级总时限（接受）

> 编号：DEC-004 · 日期：2026-12-11 · 批准人：主 Agent · 状态：**APPROVED**
> 关联：`TASK-006` · 来源：TASK-006 复核 Note 1（复核 Agent 查出，任务书 §4.1 与生产接线矛盾）

---

## 1. 背景

TASK-006 任务书 §4.1 原句断言：压缩用的 `Compactor` 自己构造 `RetryPolicy`，
默认 `request_timeout_s=None` ⇒ **不受请求级总时限影响**。

复核阶段核对生产代码，发现该断言与接线事实不符：

| 事实 | 位置 |
|---|---|
| `_compactor_for` 把 `retry=config.retry` 整个传给 `Compactor` | `agent/runtime/agent_loop/loop.py:181-193` |
| `Compactor.__init__` 是 `retry or RetryPolicy(...)`，非空即直接用 | `agent/context/builder/compact.py:128` |

**结论**：一旦配置了 `UA_LLM_REQUEST_TIMEOUT_S`，摘要流同样受总时限约束。
代码实现与"设计意图"一致，错误的是任务书表述。

## 2. 问题

压缩摘要流是否**应该**受请求级总时限约束？

- 压缩本身就是一次完整的 LLM 调用，网关不返回时同样会卡住整个 turn；
- 若不受约束，恰恰是"最不该挂住"的位置留了后门——压缩卡住意味着 turn 根本进不去干活；
- 但摘要流有自身的重试策略（`max_attempts=2`、较短的 backoff），与主对话流的语义略有差异。

## 3. 备选方案

| 方案 | 影响 | 结论 |
|---|---|---|
| A. 接受继承：压缩流也受 `request_timeout_s` 约束 | 与"所有 LLM 调用都有总时限"一致；默认 `None` 时零变化 | **采纳** |
| B. 让 `_compactor_for` 显式传 `request_timeout_s=None`，压缩永不超时 | 需新增参数覆盖逻辑，且把"易卡点"排除在保护外 | 否决：与 G10 目标相反 |
| C. 回退实现，强制 `Compactor` 自建 `RetryPolicy` | 破坏既有 `retry` 注入接口，`TASK-005` 的接线模式作废 | 否决：成本高、收益负 |

## 4. 最终方案（A）

1. **行为**：`request_timeout_s` 生效时，主对话流与压缩摘要流**都**受同一总时限约束。
2. **默认**：`None` 时两条路径均零开销，与引入前逐字一致（符合 `DEC-002` 口径 A）。
3. **文档**：`TASK.md §4.1`、`DESIGN.md`、`IMPLEMENTATION.md` 均须写明"压缩流同样受约束"，
   **不得再出现"不受影响"的表述**。
4. **语义归属**：超时仍抛 `LLM_TIMEOUT`（请求级），不产生 `TURN_TIMEOUT`——与 `DEC-003` 一致。

## 5. 影响范围

- 改变：配置 `UA_LLM_REQUEST_TIMEOUT_S` 后，压缩阶段也可能以 `LLM_TIMEOUT` 中断；
  `_maybe_compact` 失败时的既有语义（已完成部分不回滚）不变。
- 不改变：`RetryPolicy` 默认值、`Compactor` 的构造契约、工具级超时、`TurnEndReason` 闭集。

## 6. 流程约束（本决策附带）

复核 Agent 在复核中**直接修改并提交了任务书**（`afff613`）。该改动经查为纯事实更正、
未触碰 §15 用例 / §16 验收 / §17 变异，故不返工；但**流程上属越界**。约束如下：

1. 复核 Agent **只能读与跑**，发现问题**只上报**，不得写任何文件（含文档）；
2. 任务书更正由主 Agent 决定并落笔，或由主 Agent 授权后执行；
3. 审查者不得以"改标准"的方式让实现看起来合规——本次因改动内容是"承认实现正确、任务书错误"
   且全程披露，才予认可；此为例外，不构成先例。
4. **任何人不得直接向 `main` 提交**（本次 `afff613` 的父提交是 `a772b1c`，即直接落在 main）。
   实施与复核 Agent 只能在自己任务的 worktree / 分支上提交；`main` 只由主 Agent 合并接收。
   与 `AGENTS.md §5`「一个任务一个分支，main 只接收合并」一致，此前未被点名执行，现明确。
