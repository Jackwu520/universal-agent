# TEST_REPORT — TASK-002

> 全部数字来自本机真实执行，原始输出照贴，未修改。执行时间 2026-12-11，工作树 `E:/ua-wt/task-002`。

## 1. 环境

| 项 | 值 |
|---|---|
| OS | Windows（win32） |
| 解释器 | `E:/industry-agent/.venv/Scripts/python.exe`（Python 3.13.14） |
| pytest | 9.2.0（asyncio mode=AUTO） |
| worktree | `E:/ua-wt/task-002`，分支 `task/task-002-n2-test` |
| 依赖注入 | `PYTHONPATH=E:/ua-wt/task-002/src`（worktree 内无 `.venv`） |

### 1.1 先证明导入的是 worktree 的代码

```bash
$ PYTHONPATH="E:/ua-wt/task-002/src" "E:/industry-agent/.venv/Scripts/python.exe" \
    -c "import universal_agent.agent.runtime.agent_loop.loop as m; print(m.__file__)"
E:\ua-wt\task-002\src\universal_agent\agent\runtime\agent_loop\loop.py
```

路径落在 `E:\ua-wt\task-002\src`，不是主仓库。

## 2. 执行的命令与原始输出

### 2.1 单元测试（本任务新增用例所在文件）

```bash
$ PYTHONPATH="E:/ua-wt/task-002/src" "E:/industry-agent/.venv/Scripts/python.exe" \
    -m pytest tests/unit/test_turn_stopping.py -o addopts="" -v -p no:cacheprovider --tb=short
collecting ... collected 5 items

tests/unit/test_turn_stopping.py::test_no_handler_keeps_the_old_completion_path PASSED [ 20%]
tests/unit/test_turn_stopping.py::test_nudge_keeps_the_turn_alive_and_puts_the_note_in_the_next_system PASSED [ 40%]
tests/unit/test_turn_stopping.py::test_stop_ends_the_turn_as_blocked_with_the_gate_reason PASSED [ 60%]
tests/unit/test_turn_stopping.py::test_stop_with_tool_calls_runs_the_tools_before_stopping PASSED [ 80%]
tests/unit/test_turn_stopping.py::test_handler_crash_fails_open_to_the_old_behavior PASSED [100%]

============================== 5 passed in 0.71s ==============================
```

### 2.2 集成回归

```bash
$ PYTHONPATH="E:/ua-wt/task-002/src" "E:/industry-agent/.venv/Scripts/python.exe" \
    -m pytest tests/integration/test_agent_loop.py -o addopts="" -q -p no:cacheprovider --tb=short
................                                                         [100%]
16 passed in 1.10s
```

### 2.3 两组一起跑 + junit 交叉验证

```bash
$ PYTHONPATH="E:/ua-wt/task-002/src" "E:/industry-agent/.venv/Scripts/python.exe" \
    -m pytest tests/integration/test_agent_loop.py tests/unit/test_turn_stopping.py \
    -q -p no:cacheprovider --junitxml="$TEMP/ua-task002.xml"
.....................                                                    [100%]
EXIT=0
```

junit 汇总（`$TEMP/ua-task002.xml`）：

```
<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="21" ...>
```

`tests="21"` = 16 集成 + 5 单元；`failures="0"`、`errors="0"`。

### 2.4 Ruff

```bash
$ PYTHONPATH="E:/ua-wt/task-002/src" "E:/industry-agent/.venv/Scripts/python.exe" -m ruff check src tests
All checks passed!
EXIT=0
```

### 2.5 mypy（按 `pyproject.toml` 的 `files = ["src/universal_agent"]`）

```bash
$ PYTHONPATH="E:/ua-wt/task-002/src" "E:/industry-agent/.venv/Scripts/python.exe" -m mypy
Success: no issues found in 200 source files
EXIT=0
```

## 3. 新用例四条断言的行号对照

函数：`test_stop_with_tool_calls_runs_the_tools_before_stopping`
（`tests/unit/test_turn_stopping.py:181`）

| 任务书要求 | 断言 | 行号 |
|---|---|---|
| ① 工具确实执行了：有对应 `tool_result`，不只有 `tool_call` | `assert [e.data["tool_call_id"] for e in calls] == ["c1"]` | `:212` |
| | `assert len(results) == 1` | `:213` |
| | `assert payload["tool_call_id"] == "c1"` | `:216` |
| | `assert results[0].tool_result_code() is None` | `:218` |
| | `assert payload["is_error"] is False` | `:219` |
| | `assert isinstance(first["text"], str) and first["text"].strip()` | `:224` |
| ② `BLOCKED` 且 `error["message"] == reason` | `assert result.reason is TurnEndReason.BLOCKED` | `:226` |
| | `assert result.error is not None` | `:227` |
| | `assert result.error["message"] == reason` | `:228` |
| ③ `step/start` 与 `step/end` 数量相等 | `assert seq.count(...STEP_START) == seq.count(...STEP_END) == 1` | `:231` |
| （附加）结果先落盘再收尾 | `assert seq.index(...TOOL_RESULT) < seq.index(...TURN_END)` | `:233` |
| ④ 模型只调 1 次、`steps == 1` | `assert fake.calls == 1` | `:235` |
| | `assert result.steps == 1` | `:236` |

`fake.calls == 1` 有物理保证：脚本只给了一条 `tool_stream`，第二次调用会命中
`FakeLlm` 的 `AssertionError("FakeLlm script exhausted")`。

## 4. 四态分列

| 项 | 状态 | 证据 |
|---|---|---|
| 新增用例 `test_stop_with_tool_calls_runs_the_tools_before_stopping` | **PASS** | §2.1 |
| 既有 4 项（`no_handler` / `nudge` / `stop` / `handler_crash`） | **PASS** | §2.1 |
| `tests/integration/test_agent_loop.py`（16 项） | **PASS** | §2.2、§2.3 junit |
| `ruff check src tests` | **PASS** | §2.4 |
| `mypy`（`src/universal_agent`，200 文件） | **PASS** | §2.5 |
| `python scripts/check.py`（全量质量门） | **NOT_RUN** | 任务书未要求；worktree 无 `.venv`，全量跑会触碰 live 标记与主仓库解释器混用，超出本任务范围 |
| `pytest tests/architecture`（分层/文档布局） | **NOT_RUN** | 越界风险：本任务新增的 `docs/development/tasks/TASK-002/` 可能触发 `test_docs_layout`，但那属于主 Agent 的合入门，不是本任务验收项 |
| 真实 LLM / 真实设备 / 真实网络 | **NOT_RUN（按设计必须不跑）** | 安全约束；全程 `FakeLlm` + `list_dir` |
| 任何 BLOCKED 项 | **无** | 沙箱未阻止写文件 |

## 5. 失败与异常记录

1. 首次跑新用例失败过一次：断言 `"(empty)" in json.dumps(results[0].data)` → 实际内容是
   `sessions/`（`Harness` 会在 `tmp_path/sessions` 建日志目录）。**这是断言写错了，不是代码错**；
   已改为断言 `is_error is False` + 首个文本块非空，未放宽任何任务书要求的判定。
2. 每条 pytest 命令收尾时，工具侧都附加一句"命令被安全策略拦截…"。但 pytest 自身的
   汇总行与退出码均正常（`5 passed` / `16 passed` / `EXIT=0`），junit `failures=0 errors=0`。
   按 `AGENTS.md` §6 的口径，判红绿只认 junit 的 `failures`/`errors`。**未观察到
   `SAFE_DELETE_BULK_CONFIRM_REQUIRED` 导致的退出码 1。**

## 6. 剩余风险

- 断言依赖 `list_dir` 输出非空：若未来 `Harness` 不再在 `tmp_path` 下建任何目录，用例会红。
  已知且可控（弱于断言具体字符串）。
- 未覆盖"NUDGE + 有工具调用"的组合分支（`loop.py:768`），属任务书非目标。
- 断言 `seq.count(...) == 1`：若未来 `_run_tools` 拆成多 step，用例需同步调整；
  这属于契约变更，本就应当触发红灯。
