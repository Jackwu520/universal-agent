# DESIGN — TASK-003

## 1. 问题形状

`turn-stopping` 的 `STOP` 与 `max_steps` 耗尽都收成 `TurnEndReason.BLOCKED`，且错误码都写
`UNKNOWN`。同一份文件里 `_step_blocked()` 注释却主张"有语义的拒绝不该压成 UNKNOWN"。
后果不是崩溃而是**归因丢失**：日志/UI/指标只能读 `message` 文本。

## 2. 方案

在 `ErrorCode` 闭集新增一节：

```python
# —— Agent Loop ——
TURN_STOPPED = "TURN_STOPPED"
```

`loop.py` 两处 STOP 分支的 `code` 由 `UNKNOWN` 改为 `TURN_STOPPED`；`max_steps` 分支不动。

### 备选与被否理由

| 方案 | 否决理由 |
|---|---|
| 维持 `UNKNOWN` + 文本区分 | 违反文件内既有原则，文本不可程序判定 |
| 复用 `TOOL_BLOCKED` / `GOAL_INVALID` | 语义错位（工具被拦 / 目标视图过期） |
| 新增 `STOPPED` / `TURN_BLOCKED` 等名 | 命名须遵循「领域_具体原因」；`TURN_STOPPED` 指明"是谁停的、为何停" |

## 3. 数据结构与接口

- `ErrorCode.TURN_STOPPED`（`StrEnum`）：`str()` == `"TURN_STOPPED"`。
- `TurnResult.error`（`dict[str, Any] | None`）：STOP 时为 `{"code": "TURN_STOPPED", "message": stop.reason}`。
  该字典进 `turn/end` 事件的 `error` 字段，`to_json()` 可序列化，满足"异常必须可序列化"。
- 未新增类、未改函数签名、未引入抽象。

## 4. 调用流程

```
_drive()
  └─ stop = await _turn_stop_gate(turn, step, finish, tool_calls)
       ├─ not calls → STOP → TurnResult(BLOCKED, error={code: TURN_STOPPED, message: stop.reason})
       └─ calls     → NUDGE 记 notes → _run_tools() → STOP → 同上
  └─ while 自然结束（max_steps 耗尽）→ TurnResult(BLOCKED, error={code: UNKNOWN, ...})
```

## 5. 异常与安全

无新增异常路径；`STOP` 是正常判定。`_turn_stop_gate` 的 fail-open 行为不变
（handler 抛异常 → 退回旧 `COMPLETED` 路径）。不触网、不触设备。

## 6. 测试设计

| 用例 | 目的 |
|---|---|
| `test_stop_ends_the_turn_as_blocked_with_the_gate_reason`（追加断言） | 无工具调用 STOP 的码值是 `TURN_STOPPED` |
| `test_stop_with_tool_calls_runs_the_tools_before_stopping`（追加断言） | 有工具调用 STOP 的码值是 `TURN_STOPPED` |
| `test_step_budget_exhaustion_stays_unknown`（新增） | 反向守护：预算耗尽仍是 `UNKNOWN` |

新守护用例刻意不注册 handler：`waterfall` 零监听者返回 `CONTINUE`，因此每步都跑工具，
第 `max_steps` 步之后由 while 条件自然退出，走预算分支——这是 `UNKNOWN` 的唯一来源之一，
与 STOP 分支构成对照。

## 7. 取舍

- **只改码值，不改事件结构**：下游若按 `reason == BLOCKED` 分流，行为完全不变；
  只有按 `code` 分流的新逻辑才会看到新值。
- **不给 `max_steps` 也造新码**：`DEC-001` §6.2 明确留待 P1-03 评估，本任务不预设结论。
- **新用例放在单元文件而非集成文件**：契约归属 `turn-stopping`，与既有 5 项同处一文件便于回归。
  代价是与 `tests/integration/test_agent_loop.py::test_step_budget_blocks_turn` 有少量场景重叠——
  但那一条只断言 `reason/steps`，不断言 `code`，本任务是补上码值维度，不重复。
