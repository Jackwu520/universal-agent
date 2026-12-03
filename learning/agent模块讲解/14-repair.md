# 14 - repair.py：崩溃修复（session/ 子包）

> 位置：`agent/session/repair.py`（195 行）
> 对应 Harness：`packages/core/session/src/repair.ts`（`openTurnClosers()` / `ToolCallRecovery` / `interruptedTurnClosers()`）

## 一句话定位

**崩溃后的补账员**：进程死在中途留下的"开着的 turn / step / 没结果的工具调用"，全部**补成合法日志**——补全，不抹除。

## 为什么需要这个文件

**为什么不能"发现没闭合就丢掉这一轮"？** 日志是事实。这一轮里可能已经执行过 `send_email`、`transfer_money`、`rm -rf`。把整轮丢掉，等于让系统假装那些副作用没发生——而模型的下一步决策正是基于"世界现在是什么状态"。

**为什么必须补 tool/result，而不是只补 turn/end？** provider 会校验 assistant 消息里的每个 tool_call 都有对应的 tool 消息，缺一条 → 下次请求直接 400（dangling tool call）→ 你面对的是一个**永远打不开的会话**。修复的目的正是让它能继续用。

**两种"未结算"不能用同一句话**（资金问题级别的细节）：

| 日志里看到的 | 事实 | 给模型的话 |
|---|---|---|
| 有 tool/call，没 tool/result | 工具**真的开始执行了**，结果未知，可能有副作用 | "只读或幂等可重试；可能有副作用时先核实外部状态或问用户" |
| 只有 assistant 的 tool_calls，连 tool/call 都没有 | **压根没开始** | "未执行，如仍需要请重试" |

用同一句话会怎样？模型会对一个可能已经下过单的操作重试下单。**这不是措辞问题，是资金问题。** 措辞刻意写成"可执行的判断依据"而不是"出错了"——模型看到"出错了"只会道歉，看到"只读或幂等才可重试"才知道下一步做什么。

## 重要函数解析

### `TOOL_OUTCOME_UNKNOWN` / `TOOL_NOT_STARTED`（47-48 行）

两个错误码，对应 Harness 的同名常量。写进补出来的 tool/result 的 payload，结构化地区分两种中断——调用方可以按码处理，不用解析中文文案。

### `_CLOSER_TEXT`（52-62 行）

`dict[bool, str]`：`True` = 执行过但结果未知（谨慎措辞），`False` = 没执行（放心重试）。注释点题：措辞是"判断依据"不是"道歉信"。

### `_PendingCall`（65-72 行）

一条欠账的记录：`call_id`、`name`、发生在哪轮哪步、`started` 标记（False = 只有 assistant 提出过，True = 流水线真的开始跑了）。

### `_scan(events)`（98-148 行）—— 一遍扫描的状态机

扫一遍日志得出"停在哪轮哪步、欠哪些账"。事件驱动的登记/升级/清账：

| 事件 | 对 pending 的动作 |
|---|---|
| `assistant/message`（带 tool_calls） | **登记**：`started=False`——模型提出调用 = 开始欠一条结果，但它可能压根没执行 |
| `tool/call` | **升级**：`started=True`——流水线真的开始跑了，"可能没执行"升级成"可能已产生副作用" |
| `tool/result` | **清账**：按 `tool_call_id` 弹出 |
| `turn/start` / `turn/end` / `step/end` | **边界即结算**：清空 pending。注释里有个保守判断："step 已结束但仍有 pending"是日志自相矛盾——相信边界事件，清空 |

返回 `(open_turn, open_step, pending)`：open_turn 为 None 说明日志平衡，无需修复。

### `RepairReport`（74-95 行）—— 修复留痕

frozen dataclass：修了哪轮哪步、补了几条结果、写入了哪些事件。`describe()` 给调用方打印/审计。**静默修复等于没有修复**——修复本身也要可审计。

### `apply_interrupted_closers(session)`（151-195 行）—— 补账动作

顺序**不能变**：先 tool/result → 再 step/end → 最后 turn/end{INTERRUPTED}。

- tool/result 按 assistant 消息里的**原始顺序**补（保持 transcript 可读），措辞按 `started` 选，错误码按 `started` 选；
- step/end 和 turn/end 都带 `TurnEnd(TurnEndKind.INTERRUPTED, detail="进程中断，恢复时补写")`；
- turn/end 还带上 `session.turn_usage(open_turn)`——被中断那轮的用量照常结算。

为什么顺序不能变？反过来会写出"turn 已结束、里面还飘着一条 tool/result"的日志——投影时那条结果会被当成**下一轮**的东西，语义错位。

**只被恢复路径调用**——运行中的 Agent 永远不会写 `interrupted`（docstring 第 34 行）。

## 全文件功能概括

repair 是持久化三件套的**修复层**：回答"日志停在哪、欠了哪些账、怎么补"。三个动作——**扫描**（_scan 一遍状态机：登记/升级/清账）、**补写**（按顺序补 tool/result → step/end → turn/end，措辞按"执行没执行"分两种）、**留痕**（RepairReport）。它的哲学与 session 的 append-only 同源：**日志是事实，修复永远是补全不是抹除；连修复动作本身也要入账、可审计。**

## 流程图

```
SessionStore.open(sid, repair=True)
        │
        ▼
apply_interrupted_closers(session)
        │
        ▼
_scan(session.events)                ← 一遍扫描，纯读
  turn/start ──→ open_turn=N，清 pending
  assistant 带 tool_calls ──→ pending[id] = {started: False}   "可能没执行"
  tool/call ──→ pending[id].started = True                     "可能已执行"
  tool/result ──→ 清账
  step/end / turn/end ──→ 边界即结算
        │
  open_turn 是 None？── 是 ─→ RepairReport()（日志平衡，无需修复）
        │ 否
        ▼
① 逐个 pending 补 tool/result
     started=False → "未执行，请重试"            [TOOL_NOT_STARTED]
     started=True  → "结果未知，谨慎重试"         [TOOL_OUTCOME_UNKNOWN]
        │
        ▼
② open_step 存在 → 补 step/end{INTERRUPTED}
        │
        ▼
③ 补 turn/end{INTERRUPTED} + turn_usage 结算
        │
        ▼
RepairReport(turn, step, 补了几条, events) → session.repair_report 留痕
        │
        ▼
日志合法：每个 tool_call 都有配对 result → provider 不会 400 → 会话可继续
```

## 与 DeepSeek Harness 的对应

| 本文件 | Harness |
|---|---|
| `_scan` 的边界清账 | 同款三时机（turn/start、turn/end、step/end） |
| `started` 两态 | `ToolCallRecovery` 的 started 区分 |
| `_CLOSER_TEXT` 两措辞 | TOOL_OUTCOME_UNKNOWN / TOOL_NOT_STARTED 语义 |
| `apply_interrupted_closers` 顺序 | `interruptedTurnClosers()` 的 closers 序 |

## 关联模块

| 模块 | 关系 |
|---|---|
| [03-session.md](03-session.md) | 依赖 `append_synthetic_tool_result` / `append_step_end` / `append_turn_end` 三个写入口 |
| [13-codec.md](13-codec.md) | 补出来的事件经 codec 落盘，成为日志的普通部分 |
| [15-persistence.md](15-persistence.md) | 唯一调用者：`SessionStore.open()` 恢复链的最后一步 |
| turn.py（`TurnEndKind.INTERRUPTED`） | 补写轮次结束事实所用的类型 |
