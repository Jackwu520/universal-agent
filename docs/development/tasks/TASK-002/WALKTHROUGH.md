# WALKTHROUGH — TASK-002

## 这条测试在讲一个什么故事

模型说"我要看一眼目录"，然后决定收工。系统里的策略（`agent/turn-stopping` 的 handler）这时
回了一句 **STOP**。

问题来了：STOP 到底是"立刻收工，这一步的工具别跑了"，还是"跑完这一批再收工"？

代码选的是后者（`loop.py:764-781`）。原因很实在：如果跳过工具，历史里就会留下一条
"模型请求了调用，但没有结果"的记录。下一次把历史发给模型网关时，网关会认为这个会话的协议
坏了，直接拒收。**一次图省事的收工，会让整个会话从此发不出去。**

这条测试就是把这句话变成机器能检查的东西。

## 它怎么工作

`tests/unit/test_turn_stopping.py` 顶部那套 `Harness` 造了一个小而真的世界：

```
SessionLog（jsonl 落盘） ← Agent → FakeLlm（脚本化，不联网）
                              ↓
                        ToolExecutor → ToolRegistry（build_default_tools） → list_dir
```

测试做的事只有三步：

1. 给 `FakeLlm` 一条脚本：**这次回复不是文字，而是一个工具调用** `list_dir(".")`。
   脚本用 `tool_stream([("c1", "list_dir", {"path": "."})])` 写出来。
2. 挂一个策略：看到"要收工"就返回 `STOP`，理由写"目标已完成，别再折腾了"。
3. `agent.send(...)` + `agent.run_turn()`，然后**只从落盘的日志和返回值**看结果。

## 断言在守什么

| 看哪里 | 期望 | 一句话解释 |
|---|---|---|
| 日志里的 `tool/call` | 一条，id 是 `c1` | 模型确实请求了 |
| 日志里的 `tool/result` | 一条，`tool_call_id` 也是 `c1`，无错误码，内容非空 | **工具真的跑了**，不是记一笔就走 |
| `result.reason` / `error["message"]` | `blocked` / 就是那句理由 | 收工方式与原因都没被改写 |
| `step/start` 与 `step/end` | 各 1 条，数量相等 | 日志没有"半个 step" |
| 顺序 | `tool/result` 在 `turn/end` 之前 | 结果先落盘，再收尾 |
| `fake.calls` / `result.steps` | 都是 1 | 没有为了收工再问模型一次 |

其中"模型只调 1 次"不是靠自觉：脚本只有一条，第二次调用会让 `FakeLlm` 直接抛
`script exhausted`。

## 怎么自己验证

```bash
cd E:/ua-wt/task-002
PYTHONPATH="E:/ua-wt/task-002/src" E:/industry-agent/.venv/Scripts/python.exe \
  -m pytest tests/unit/test_turn_stopping.py -o addopts="" -v -p no:cacheprovider
```

预期：5 passed。

想亲眼看它红一次：把 `loop.py:771` 的 `await self._run_tools(calls, turn, step)` 挪到
`if stop.decision is TurnStopDecision.STOP: return ...` 之后，再跑这条用例——工具结果会消失，
第一条断言立刻红。**不要提交这个改动**，看完就还原。

## 怎么扩展

- 想覆盖"NUDGE + 有工具调用"（`loop.py:768`）：同样用 `tool_stream` 起步，handler 返回
  `NUDGE`，断言提醒出现在**下一步**的 system 里（本次未做，属任务书非目标）。
- 想验证"一次回复里多个工具调用"：`tool_stream` 接受列表，传
  `[("c1", "list_dir", {...}), ("c2", "glob", {...})]` 即可，断言改为两个 id 都在 `tool/result` 里。
- 想验证工具报错也要有结果：把工具换成 `read_file` 读一个不存在的路径，断言
  `tool_result_code()` 非 `None` 但仍然存在 `tool/result`——"失败"也是"有结果"。

## 当前限制

- 只覆盖 `calls > 0` 的 STOP 分支；`calls == 0` 的 STOP 由既有第 3 项覆盖，两者不重叠。
- 依赖 `list_dir` 返回非空文本；`Harness` 会在 `tmp_path/sessions` 下建日志目录，所以工作区
  非空。若那个行为变了，用例会红——这是刻意的耦合，不是巧合。
- 不验证网关那侧的行为（"孤儿 tool_calls 会被拒"是外部事实），只验证"本仓库不会制造孤儿"。
