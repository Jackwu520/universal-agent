# DEC-001 · 新增 `ErrorCode.TURN_STOPPED`

> 编号：DEC-001 · 日期：2026-12-11 · 批准人：用户（"继续，新开"）· 状态：**APPROVED**
> 关联：`TASK-003` · 来源：TASK-001 复核记录 N1

---

## 1. 背景

TASK-001 实现了 `agent/turn-stopping` 决策链。策略返回 `STOP` 时，turn 以 `BLOCKED` 收尾，错误码复用了 `ErrorCode.UNKNOWN`（`loop.py:748` 无工具调用分支、`loop.py:780` 有工具调用分支）。

## 2. 问题

`loop.py` 自己的 `_step_blocked()` 注释里写着：

> 保留 `AgentError` 的错误码：拒绝常常是有语义的（策略拒绝、配额用尽），统一成 UNKNOWN 会让人分不清"钩子说不行"和"钩子写崩了"。

同一份文件里，`turn-stopping` 的 STOP 却正好把"策略有意判定"压成了 `UNKNOWN`，与 `max_steps` 耗尽（`loop.py:791`，也是 `UNKNOWN`）无法区分。后果不是崩溃，而是**归因丢失**：日志、UI、未来的指标都只能靠 message 文本猜。

## 3. 备选方案

| 方案 | 评价 |
|---|---|
| A. 维持 `UNKNOWN` + 消息文本区分 | 零改动，但违反文件内既有原则，且文本不可被程序判定 |
| B. 复用 `ErrorCode.TOOL_BLOCKED` / `GOAL_INVALID` | 语义错位：前者是工具被拦，后者是目标视图过期 |
| C. **新增 `TURN_STOPPED`** | 语义唯一、可程序判定；代价是动错误码闭集（公共接口） |

## 4. 最终方案（C）

在 `src/universal_agent/agent/kernel/exceptions/errors.py` 的 `ErrorCode` 闭集中新增：

```python
# —— Agent Loop ——
# `turn-stopping` 策略主动结束 turn。单独一类：它不是"出错了"，也不是"预算用尽"，
# 而是"有人按规则叫停"——三种归因的下一步动作不同（改策略 / 加预算 / 查故障）。
TURN_STOPPED = "TURN_STOPPED"
```

命名遵循现有规则「领域_具体原因」。`loop.py` 两处 STOP 分支改用该码。

## 5. 影响范围

- **改变**：`turn/end{reason: blocked}` 事件里 `code` 字段的取值（从 `UNKNOWN` → `TURN_STOPPED`）。
- **不改变**：`TurnEndReason` 七元闭集、`BLOCKED` 的语义、`max_steps` 耗尽的错误码（仍是 `UNKNOWN`，本决策不顺手改，避免一次改两件事）。
- **兼容性**：目前生产装配层没有注册任何 `turn-stopping` handler，因此对现有会话零行为变化；只有接了策略才会出现该码。
- **下游**：任何按 `code == "UNKNOWN"` 分流的 UI/日志逻辑不会误判"卡死"。

## 6. 后续约束

1. 以后新增错误码仍须走本流程（用户批准 + 决策记录），不得由实施 Agent 自行扩容。
2. `max_steps` 耗尽是否也要独立错误码，留待 P1-03（超时/预算）一起评估，本决策不预设结论。
