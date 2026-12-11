# DESIGN — TASK-002

> 生产代码零改动。本文描述的是**一条测试的设计**：它要证明什么、为什么这样证明、为什么不用别的写法。

## 1. 要证明的不变量

`loop.py` 里 `agent/turn-stopping` 的 STOP 有两种落点，语义不同：

| 位置 | 本步有工具调用？ | STOP 的含义 |
|---|---|---|
| `loop.py:741` | 否 | 说完就收工，`BLOCKED` |
| `loop.py:773` | 是 | **跑完这一批工具再收工**，`BLOCKED` |

第二种是实施 Agent 在 TASK-001 自行补的行为（原任务书没写），也是本次唯一没有测试覆盖的分支。
它守的不变量是：**turn 结束时，日志里不许存在没有结果的 `assistant.tool_calls`**。
理由不是风格，是协议：下一次请求会把这条历史发给网关，孤儿的 `tool_calls` 会被判成协议错误，
整个会话从此发不出去。

## 2. 类与函数

- 复用 `Harness`（`tests/unit/test_turn_stopping.py:43`）：`FrozenClock` + `JsonlStore` +
  `FakeLlm` + `TypedEventBus` + `LocalExecution(Workspace(tmp_path))` + `build_default_tools`
  + `Policy(mode=ALLOW)`。**不改一行 Harness**。
- 新增 `test_stop_with_tool_calls_runs_the_tools_before_stopping(tmp_path)`。

## 3. 接口与数据结构

- 脚本：`[tool_stream([("c1", "list_dir", {"path": "."})])]`。
  - `tool_stream`（`tests/fakes/fake_llm.py:49`）是 fake 表达 `tool_calls` 的唯一方式：
    按 `(call_id, name, arguments)` 生成 `BlockStart(kind="tool_call")` + `ToolCallDelta`
    （参数按 5 字符切片，模拟真实分片）+ `BlockEnd`，末尾补 `FinishChunk(reason=TOOL_CALLS)`。
  - 脚本**只有一条**：若 agent 意外再调一次模型，`FakeLlm.stream` 会抛
    `AssertionError("FakeLlm script exhausted")`，于是"只调 1 次"不是纸面断言。
- 工具：`list_dir`（`definitions/files.py`，`DangerLevel.READ`，`concurrency_safe=True`）。
  只读、不写盘、不联网、不碰设备；工作区是 `tmp_path`。
- 观察点全部来自 `SessionLog.events`（`SessionEvent` 信封）与 `TurnResult`，不读私有字段。

## 4. 调用流程

```
agent.send("看一眼目录就收工")
  └─ run_turn()
       ├─ step_start
       ├─ FakeLlm → tool_stream → folded.message.tool_calls = [c1: list_dir]
       ├─ _turn_stop_gate(tool_calls=1) → handler 返回 STOP(reason=...)
       ├─ calls 非空 ⇒ 不进 `if not calls:` 分支（loop.py:739）
       ├─ _run_tools(calls, ...)
       │    ├─ tool/call, tool/start
       │    ├─ executor.run_batch → 真实执行 list_dir
       │    ├─ tool/result
       │    └─ step_end(finish="tool_calls")
       └─ STOP ⇒ TurnResult(reason=BLOCKED, error={"message": reason}, steps=1)
```

## 5. 四条断言的设计理由

| # | 断言 | 为什么必须是它，而不是别的 |
|---|---|---|
| 1 | `tool/result` 存在且 `tool_call_id == "c1"`，`tool_result_code() is None`，内容非空 | 只查 `tool/call` 会把"记了一笔就跳过"当成通过；只查条数会把"报错顶替执行"当成通过。要求同一个 id 才证明是**这一条**调用的结果 |
| 2 | `result.reason is BLOCKED` 且 `error["message"] == reason` | STOP 必须真的把 turn 收掉（否则退化成 CONTINUE，测试无意义）；原因逐字保留是既有 4 项的同一契约，这次换分支再验一遍 |
| 3 | `step/start` 数 == `step/end` 数 == 1 | 收工若靠"跳过 step_end"实现，日志重放会失衡。等号两边都锁死，避免"两边都少一条"也算相等 |
| 4 | `fake.calls == 1` 且 `result.steps == 1` | 工具执行后不许为了"再问一次模型"多花一步；这一点由"脚本只有一条"物理保证，断言是显式化 |

附加一条顺序断言 `tool/result` 早于 `turn/end`：证明结果是**先落盘**才收尾的，而不是并发抢跑。

## 6. 备选方案与取舍

- **用 `write_file` 更"有实感"**：否决。会写盘，违背"只读工具"的安全约束；`list_dir` 同样走完
  `ToolExecutor` → `Policy` → 真实 handler 全链路，覆盖不损失。
- **断言完整的 `types_of(log)` 事件序列**：否决。那会把测试钉死在 `tool/start`、`drift` 等与
  本不变量无关的事件上，未来加一条控制面事件就误红。本次只要"结果存在 + 序号上式先后"。
- **新建 fixture / 复制一份 Harness**：否决。既有 Harness 已经够用，复制会让两份缓慢漂移。
- **给策略加一个"只在有工具调用时 STOP"的开关**：不需要。handler 无条件返回 STOP 就够了——
  本步恰好有工具调用，正是要测的形状。

## 7. 安全与异常

- 不触发真实 LLM：`LlmRegistry` 里注册的是 `FakeLlm`。
- 不联网、不碰设备：工具是 `list_dir`，`Workspace` 监狱在 `tmp_path`。
- 策略 handler 不抛异常：本用例测的是 STOP 的正常路径；崩溃路径由既有第 4 项覆盖。
