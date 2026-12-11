# IMPLEMENTATION — TASK-002

## 1. 文件变更清单

| 文件 | 动作 | 说明 |
|---|---|---|
| `tests/unit/test_turn_stopping.py` | 追加 | 新增 1 个测试函数（+58 行）；import 行追加 `tool_stream`（1 行改动） |
| `docs/development/tasks/TASK-002/{TASK,DESIGN,IMPLEMENTATION,TEST_REPORT,WALKTHROUGH,HANDOFF}.md` | 新增 | 六份交付物 |
| `src/**` | **未改动** | 生产代码零变更 |
| `tests/integration/**`、`tests/architecture/**`、`pyproject.toml`、`.env`、`AGENTS.md` | **未改动** | 禁区 |

`git diff --stat`（提交前）：

```
 tests/unit/test_turn_stopping.py | 60 +++++++++++++++++++++++++++++++++++++++-
 1 file changed, 59 insertions(+), 1 deletion(-)
```

唯一的 1 行删除是 import 语句从 `from fakes.fake_llm import FakeLlm, text_stream`
变为 `... FakeLlm, text_stream, tool_stream`。既有 4 个测试函数的函数体一字未动（见 §4 自证方法）。

## 2. 关键实现

新增函数 `test_stop_with_tool_calls_runs_the_tools_before_stopping`（`tests/unit/test_turn_stopping.py:181`）：

```python
harness = Harness(tmp_path, [tool_stream([("c1", "list_dir", {"path": "."})])])
agent, fake, log, bus = await harness.build()

async def stop(gate: TurnStopGate) -> TurnStopGate:
    return replace(gate, decision=TurnStopDecision.STOP, reason=reason)

bus.on(EVENT_AGENT_TURN_STOPPING, stop)
agent.send("看一眼目录就收工")
result = await agent.run_turn()
```

随后四组断言（行号见 `TEST_REPORT.md` §3）。要点：

- 脚本只给一条，第二次 LLM 调用会因 `FakeLlm` 脚本耗尽直接抛错——"只调 1 次"有物理保证。
- `list_dir` 是 `DangerLevel.READ` 的只读工具，工作区是 `tmp_path`，不写盘不联网。
- 断言从 `SessionLog.events` 读 `tool/call` / `tool/result` / `step/start` / `step/end`，
  不触碰 `Agent` 私有字段。

## 3. 与原设计的差异

| 设计 | 落地 | 原因 |
|---|---|---|
| 断言工具输出内容包含 `(empty)` | 改为断言 `is_error is False` 且首个内容块文本非空 | `Harness` 会在 `tmp_path/sessions` 建日志目录，`list_dir(".")` 实际返回 `sessions/`，不是 `(empty)`。断言具体字符串等于把测试钉死在 Harness 的目录布局上 |
| 未计划 | 增加一条顺序断言 `tool/result` 早于 `turn/end` | 顺手证明"结果先落盘、再收尾"，成本一行 |
| 未计划 | 只 import `tool_stream`，未动模块顶部 docstring | 保持 diff 纯追加：顶部 docstring 列的是既有 4 项，新增用例的不变量写在函数自己的 docstring 里，避免与既有 4 项的描述混在一起 |

## 4. 既有 4 项未被改动的自证

```bash
git diff main...HEAD -- tests/unit/test_turn_stopping.py | grep '^-'   # 只有 import 那一行
```

## 5. 未完成事项

无。范围外事项（不改生产代码、不补 NUDGE+工具调用的组合分支）按任务书属非目标。

## 6. 配置与依赖变化

无。未新增依赖、未改 `pyproject.toml`、未新增 fixture 体系。
