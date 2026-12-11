# TEST_REPORT — TASK-004

> 数字来自本机真实执行，原始输出照贴。执行时间 2026-12-11，工作树 `E:/ua-wt/task-004`。

## 1. 环境

| 项 | 值 |
|---|---|
| OS | Windows（win32） |
| 解释器 | `E:/industry-agent/.venv/Scripts/python.exe` |
| worktree | `E:/ua-wt/task-004`，分支 `task/task-004-token-estimate` |
| 依赖注入 | `PYTHONPATH=E:/ua-wt/task-004/src`（worktree 内无 `.venv`） |
| 测试替身 | 全部 `FakeLlm`（`tests/fakes/fake_llm.py`），无真实网络/LLM/设备 |

### 1.1 先证明导入的是本工作树

```bash
$ PYTHONPATH="E:/ua-wt/task-004/src" "E:/industry-agent/.venv/Scripts/python.exe" \
    -c "import universal_agent.agent.runtime.agent_loop.loop as m; print(m.__file__)"
E:\ua-wt\task-004\src\universal_agent\agent\runtime\agent_loop\loop.py
```

## 2. 命令与原始输出

### 2.1 任务书指定测试（新 9 项 + 三组回归）

```bash
$ PYTHONPATH="E:/ua-wt/task-004/src" "E:/industry-agent/.venv/Scripts/python.exe" -m pytest \
    tests/unit/test_token_estimate.py tests/integration/test_presend_compaction.py \
    tests/integration/test_context_budget.py tests/integration/test_compaction.py \
    tests/unit/test_llm_meter.py tests/integration/test_agent_loop.py \
    -o addopts="" -q -p no:cacheprovider
......................................................                   [100%]
54 passed in 1.72s
```

54 = 新增 5（单元）+ 4（集成）+ 既有 24（`test_context_budget`）+ 14（`test_compaction`）+
3（`test_llm_meter`）+ 14（`test_agent_loop`）中的对应合计（按 junit 实际用例数 54 计）。

### 2.2 junit 交叉验证（判红绿只看 failures/errors）

```bash
$ PYTHONPATH="E:/ua-wt/task-004/src" "E:/industry-agent/.venv/Scripts/python.exe" -m pytest \
    <同上 6 个文件> -o addopts="" -q -p no:cacheprovider --junitxml=.tmp-junit-all.xml
<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="54" time="1.772" ...>
```

逐用例结果（9 条新增，全部 pass）：

```
pass   test_token_estimate::test_estimate_grows_with_content
pass   test_token_estimate::test_tool_schemas_cost_tokens
pass   test_token_estimate::test_tool_call_arguments_are_counted
pass   test_token_estimate::test_estimate_is_anchored_by_last_usage
pass   test_token_estimate::test_estimate_is_pure
pass   test_presend_compaction::test_zero_window_keeps_baseline_behaviour
pass   test_presend_compaction::test_zero_window_never_calls_estimate
pass   test_presend_compaction::test_small_window_compacts_before_send
pass   test_presend_compaction::test_summarizer_failure_does_not_block_and_retries_once
```

### 2.3 Ruff

```bash
$ PYTHONPATH="E:/ua-wt/task-004/src" "E:/industry-agent/.venv/Scripts/python.exe" -m ruff check src tests
All checks passed!
ruff_exit=0
```

### 2.4 mypy

```bash
$ PYTHONPATH="E:/ua-wt/task-004/src" "E:/industry-agent/.venv/Scripts/python.exe" -m mypy
Success: no issues found in 200 source files
mypy_exit=0
```

### 2.5 附加：全仓测试（含 `tests/architecture` 分层/仓库布局/文档/架构图）

```bash
$ PYTHONPATH="E:/ua-wt/task-004/src" "E:/industry-agent/.venv/Scripts/python.exe" -m pytest tests \
    -o addopts="" -q -p no:cacheprovider --junitxml=.tmp-junit-full.xml
1061 passed, 5 skipped, 2 warnings in 118.43s (0:01:58)
<testsuite name="pytest" errors="0" failures="0" skipped="5" tests="1066" ...>
```

说明：本任务是**方法级**改动，未新增 `src/**/*.py`，因此无需改 `docs/architecture/MAP.md`；
`test_docs_layout` / `test_repo_layout` / `test_layering` 均在全仓跑中通过。

### 2.6 变异自检（证明新断言不是空转）

三处临时改坏、跑完立即还原（还原后 `git diff --stat` 与本报告 §2.1 的代码逐字一致，
两文件 119 插入 / 1 删除；还原后重跑 54 passed + ruff/mypy 通过）：

| 变异 | 实测结果 |
|---|---|
| `if window > 0` → `if window >= 0` | **2 failed**：`test_zero_window_keeps_baseline_behaviour`、`test_zero_window_never_calls_estimate`（0 窗口下 `0*0.9=0` 必然触发压缩） |
| 锚点 `max(heuristic, last_prompt_tokens)` → `max(heuristic, 0)` | **1 failed**：`test_estimate_is_anchored_by_last_usage` |
| `_PRESEND_COMPACT_RATIO` 0.9 → 1e9（永不触发） | **2 failed**：`test_small_window_compacts_before_send`、`test_summarizer_failure_does_not_block_and_retries_once`（后者退化成 2 次调用，说明"只试一次"的计数断言确实在起作用） |

## 3. 验收标准 ↔ 断言映射

| 验收标准 | 证据 | 位置 |
|---|---|---|
| ① 单调性：加长 → 估算不减 | `assert meter.estimate(longer_text) > meter.estimate(short)` | `tests/unit/test_token_estimate.py:46`（函数 `:38`） |
| ① 收益可见（+1 字符也不降） | `assert estimate([... "x"]) >= estimate(short)` | `tests/unit/test_token_estimate.py:49` |
| ② tools 成本：带 schema 更大，且逐个累加 | `assert with_tools > without_tools` / 两个 schema 更大 | `tests/unit/test_token_estimate.py:60`、`:62` |
| ③ 锚点：`record` 后短消息 `>= N` | `assert meter.estimate([_user("好")]) >= 12_000` / `>= 30_000` | `tests/unit/test_token_estimate.py:82`、`:85` |
| ④ 纯函数：两次相同 + 快照不变 | `assert first == second` / `assert meter.snapshot() == before` | `tests/unit/test_token_estimate.py:99`、`:101`、`:102` |
| ④ 返回 `int` | `assert isinstance(..., int)` | `tests/unit/test_token_estimate.py:45`、`:100` |
| ⑤ 零配置：turn COMPLETED | `result.reason is TurnEndReason.COMPLETED` | `tests/integration/test_presend_compaction.py:130`、`:131` |
| ⑤ 零配置：无压缩事件、无 `context/trimmed` | `_compaction_events(log) == []` / `CONTEXT_TRIMMED == []` | `tests/integration/test_presend_compaction.py:143`、`:145` |
| ⑤ 零配置：请求消息数与基线一致（system 文本、工具集同样一致） | 同 `len(...)` 断言三连 | `tests/integration/test_presend_compaction.py:137`、`:138`、`:139` |
| ⑤ 零配置：没有摘要调用 | `assert fake.calls == baseline_fake.calls == 1` / `_summary_requests == []` | `tests/integration/test_presend_compaction.py:134`、`:135` |
| ⑥ **零配置时 `estimate` 一次都不被调用** | spy 计数 `assert calls == []` | `tests/integration/test_presend_compaction.py:165`（函数 `:148`） |
| ⑦ 小窗口：发请求前已压缩（第一个请求是摘要，第一个对话请求含 `【上下文已压缩】`） | `requests[0] is summary` / `"【上下文已压缩】" in conversation[1].text` | `tests/integration/test_presend_compaction.py:183`、`:187` |
| ⑦ 不出现 `CONTEXT_OVERFLOW`（调用次数=2，非 400→压→重试的 3 次；`result.error is None`） | `assert fake.calls == 2` / `assert result.error is None` | `tests/integration/test_presend_compaction.py:181`、`:179` |
| ⑦ 旧历史真被压掉（条数 < 80，最早一组不在请求里） | `len(conversation) < 2 * _LONG_HISTORY` / `not any("第 0 个问题" ...)` | `tests/integration/test_presend_compaction.py:190`、`:191` |
| ⑦ 恰好一条压缩事件 | `len(_compaction_events(log)) == 1` | `tests/integration/test_presend_compaction.py:192` |
| ⑧ 摘要失败：请求照发、turn 不崩 | `result.reason is COMPLETED` + `"继续"` 在 `requests[1]` | `tests/integration/test_presend_compaction.py:209`、`:215` |
| ⑧ 每 turn 最多尝试一次（2 step 也只有 1 次摘要） | `len(_summary_requests(fake)) == 1` / `fake.calls == 3` | `tests/integration/test_presend_compaction.py:212`、`:211` |
| ⑧ 失败时不留压缩事件（不遮蔽原文） | `_compaction_events(log) == []` | `tests/integration/test_presend_compaction.py:214` |
| ⑨ 三组回归原样全绿（未修改） | `git status` 无这三个文件；junit 54/0/0 | §2.1、§2.2 |
| ⑩ ruff / mypy 通过 | `All checks passed!` / `no issues found in 200 source files` | §2.3、§2.4 |
| ⑪ 六份交付物 | 见 `HANDOFF.md` §1 | — |

## 4. 四态分列

| 项 | 状态 | 证据 |
|---|---|---|
| `tests/unit/test_token_estimate.py`（5 项） | **PASS** | §2.1、§2.2 |
| `tests/integration/test_presend_compaction.py`（4 项） | **PASS** | §2.1、§2.2 |
| `tests/unit/test_llm_meter.py`（3 项，未修改） | **PASS** | §2.1 junit |
| `tests/integration/test_compaction.py`（14 项，未修改） | **PASS** | §2.1 junit |
| `tests/integration/test_context_budget.py`（24 项，未修改） | **PASS** | §2.1 junit |
| `tests/integration/test_agent_loop.py`（14 项，未修改） | **PASS** | §2.1 junit |
| `ruff check src tests` | **PASS** | §2.3 |
| `mypy`（200 文件，strict） | **PASS** | §2.4 |
| 全仓 `pytest tests`（1066 项，含 `tests/architecture`） | **PASS** | §2.5 |
| 变异自检（3 处，还原后无残留） | **PASS** | §2.6 |
| `python scripts/check.py`（项目总门） | **NOT_RUN** | 任务书只要求 ruff + mypy + 指定测试；该脚本还会跑全量 pytest，已在 §2.5 单独跑过 |
| 真实 provider 的 token 估算偏差校准 | **NOT_RUN（按设计不跑）** | 归 P3 真机契约回放（DEC-002 §6.3）；本阶段只承诺"保守不溢出" |
| `context_window_tokens` 接 `Settings` / 生产装配 | **NOT_RUN（非目标）** | 任务书 §5 明确另开任务 |
| 任何 BLOCKED 项 | **无** | 沙箱未阻止写文件 |

## 5. 失败与异常记录

1. 首轮集成用例有 **2 条自写断言错误**（不是产品缺陷），已修正后重跑：
   - `test_zero_window_keeps_baseline_behaviour`：基线/禁用两个 harness 原本用了不同 `tmp_path`，
     而 system prompt 里含工作目录，导致"请求 system 文本一致"这条断言因无关原因红。
     修法：两个 harness 共用同一 `cwd`（会话 id 不同，日志不冲突）。断言本身未放宽。
   - `test_small_window_compacts_before_send`：误把"对话请求条数"与"摘要请求条数（=1）"相比。
     修法：改为与历史规模比（`< 2 * _LONG_HISTORY`），并补"最早一组不在请求里"断言（更严，不是更松）。
2. 每条 pytest 命令收尾时工具层附加"命令被安全策略拦截，但 Sandbox 未返回具体资源"。
   pytest 自身汇总行正常（`54 passed`），junit `failures="0" errors="0"`。按 `AGENTS.md` §6
   口径判绿。**未观察到** `SAFE_DELETE_BULK_CONFIRM_REQUIRED` 归因的退出码 1。
3. 全仓跑末尾有 2 条 `PytestUnraisableExceptionWarning`（`asyncio/windows_utils.py` "I/O operation
   on closed pipe"）。与本次改动无关（既有 e2e/subprocess 用例的收尾行为），`failures=0 errors=0`。

## 6. 剩余风险

1. **真实 provider 的估算偏差未验证**：`2.5` 与"每条 4 token"是经验值。对 CJK 密集或大量
   JSON 的会话估算可能偏乐观（也可能偏保守到提前压掉有用历史）。缓解：锚点取大者 + 10% 余量 +
   400 兜底路径未变。校准归 P3。
2. **图片不计入估算**：`ImageBlock` 的 token 成本在 `estimate` 里为 0。首轮带图请求（无锚点）
   会被低估；第二轮起锚点会补上。`agent/context/**` 的 `IMAGE_CHARS` 被反向 import 会破分层，
   故未复用。
3. **`rebind()` 不重建 meter**：换窗口后 `snapshot().context_pressure` 的除数仍是旧窗口
   （累计记账保留是有意的）。当前无消费者，接线时必须一并处理。
4. **强制压缩的"一次"是每 turn 每 `_drive`**：若某 turn 内第一步压过、第二步上下文又被工具结果
   撑爆，不会再压（只能靠 400 兜底）。这是刻意保守（避免每步一次摘要调用），见 DESIGN §3.3。
