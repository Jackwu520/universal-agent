# DEC-003 · 超时错误码：整轮用 `TURN_TIMEOUT`，请求级复用 `LLM_TIMEOUT`

> 编号：DEC-003 · 日期：2026-12-11 · 批准人：用户 · 状态：**APPROVED**
> 关联：`TASK-006`（原 P1-03，G10）· 来源：`CRITICAL_GAPS.md` §G10

---

## 1. 背景

G10 要求"给一次 LLM 流与整个 turn 加硬超时，超时写 `turn/end{error}` 并释放 resident 槽位"。

出任务书前核对源码，发现与任务书假设不符的两点：

1. **请求级超时已经存在**：`agent/intelligence/providers/openai_compat.py:161` 已套
   `httpx.Timeout(self._config.timeout, connect=10.0)`，默认 `UA_LLM_TIMEOUT=120`，
   超时抛 `ErrorCode.LLM_TIMEOUT`（`retryable=True`）。
2. **缺的是"总时限"**：`httpx.Timeout` 管的是**单次读写**，一个持续吐字节、永远不结束的流
   可以无限期挂着；`RetryPolicy` 也没有整体截止时间。**整轮**更没有任何上限。

所以 G10 真正缺的是两个**总时限**（流总时长 + 整轮总时长），而不是"有没有超时"。

## 2. 问题

超时写进 `turn/end{error}` 时用哪个错误码？

- 请求级流超时：已有 `LLM_TIMEOUT` 语义完全吻合，**没有理由新增**。
- 整轮超时：成因完全不同——可能模型很快但工具慢，也可能步数太多。
  复用 `LLM_TIMEOUT` 会让日志把"网关卡了"和"这一轮真的干了太多事"混成一件事，
  正是 N1 那个毛病（`UNKNOWN` 混两种原因）的翻版。

## 3. 备选方案

| 方案 | 影响 | 结论 |
|---|---|---|
| A. 请求级复用 `LLM_TIMEOUT`，整轮新增 `TURN_TIMEOUT` | 闭集 +1；两种故障可区分 | **采纳** |
| B. 两个都复用 `LLM_TIMEOUT` | 闭集零扩展，无需批准 | 否决：诊断不可分 |
| C. 整轮也复用 `UNKNOWN` | 零改动 | 否决：与 N1 同错，且 UNKNOWN 只留给兜底异常 |
| D. 只做请求级，整轮缓做 | 范围最小 | 否决：G10 的核心影响（多步任务慢性拖死 resident）没解决 |

## 4. 最终方案（A）

1. `ErrorCode` 新增 `TURN_TIMEOUT = "TURN_TIMEOUT"`，位置在 `TURN_STOPPED` 之后、`UNKNOWN` 之前。
2. **只用于整轮总时限**。请求级流超时一律沿用 `LLM_TIMEOUT`，不得改写成新码。
3. 两者同时触发时：以**先到者**为准；若同一时刻，**`Cancelled` 优先级最高**（取消是用户意志，压过任何超时）。
4. 超时必须走**正常收尾**：写 `step/end`（若已开步）、写 `turn/end{error}`、`AgentStatus` 回 `IDLE`，
   不得杀进程、不得留半个 step。
5. 超时不是"重试信号"：`TURN_TIMEOUT` 标 `retryable=False`；`LLM_TIMEOUT` 保持原样（`True`）。

## 5. 影响范围

- 改变：`turn/end{error}.code` 在整轮超时这一种情况下从 `UNKNOWN`（现状是根本没有）变成 `TURN_TIMEOUT`；
  API 与 CLI 的消费方若对 `code` 做等值判断，需知晓新增取值。
- 不改变：`LLM_TIMEOUT` 的语义与 `retryable` 标记；工具级超时（`ToolExecutor._guard`）；`CancelToken` 语义。

## 6. 后续约束

1. 不得把 `TURN_TIMEOUT` 用于"单次请求慢"——那是 `LLM_TIMEOUT`。
2. 不得让超时路径绕过 `step/start ↔ step/end` 配对。
3. 默认值必须**关闭**（`turn_timeout_s=None`），行为与引入前逐字一致；
   与 `DEC-002` 的口径 A 同一原则：新度量默认不改变既有行为。
4. 若将来要做"整体运行预算"（跨 turn 的累计时长），须另开决策，不得复用本码。
