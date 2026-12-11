# TEST_REPORT — TASK-005

> 数字来自本机真实执行，原始输出照贴。执行时间 2026-12-11，工作树 `E:/ua-wt/task-005`
> （分支 `task/task-005-window-wiring`）。判红绿只认 junit xml 的 `failures` / `errors`。

## 1. 环境

| 项 | 值 |
|---|---|
| OS | Windows（win32） |
| 解释器 | `E:/industry-agent/.venv/Scripts/python.exe` |
| worktree | `E:/ua-wt/task-005`（worktree 内无 `.venv`） |
| 依赖注入 | `PYTHONPATH=E:/ua-wt/task-005/src` |
| 测试替身 | `FakeLlm`（`tests/fakes/fake_llm.py`）+ `tmp_path`；无真实网络 / LLM / 设备 |
| junit 输出 | `.tmp/*.xml`（`.tmp/` 已被 `.gitignore:52` 忽略，不入库） |

### 1.1 先证明导入的是本工作树

```bash
$ PYTHONPATH="E:/ua-wt/task-005/src" "E:/industry-agent/.venv/Scripts/python.exe" \
    -c "import universal_agent.agent.runtime.agent_loop.loop as m; print(m.__file__)"
E:\ua-wt\task-005\src\universal_agent\agent\runtime\agent_loop\loop.py
```

## 2. 命令与原始输出

### 2.1 任务书指定：新用例 + 三组禁区回归

```bash
$ PYTHONPATH="E:/ua-wt/task-005/src" "E:/industry-agent/.venv/Scripts/python.exe" -m pytest \
    tests/integration/test_window_wiring.py tests/integration/test_presend_compaction.py \
    tests/integration/test_context_budget.py tests/integration/test_compaction.py \
    -o addopts="" -q -p no:cacheprovider --junitxml=.tmp/junit-targeted.xml
...................................                                      [100%]
35 passed in 2.50s
```

```xml
<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="35" ...>
```

35 = 新增 5（`test_window_wiring`）+ 4（`test_presend_compaction`，未改）+ 15
（`test_context_budget`，未改）+ 11（`test_compaction`，未改）。

### 2.2 `tests/architecture`（分层 / 仓库布局 / 文档 / 架构图）

```bash
$ PYTHONPATH="E:/ua-wt/task-005/src" "E:/industry-agent/.venv/Scripts/python.exe" -m pytest \
    tests/architecture -o addopts="" -q -p no:cacheprovider --junitxml=.tmp/junit-arch.xml
.............................................                            [100%]
45 passed in 1.46s
```

```xml
<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="45" ...>
```

`test_layering` 在内：`agent/runtime` 没有新增对 `platform` 的依赖（本任务唯一的新依赖边是
`platform/bootstrap → agent/runtime`，方向合法）。

### 2.3 `tests/unit`（634 项，含禁区 `test_token_estimate.py` / `test_llm_meter.py`）

```bash
$ PYTHONPATH="E:/ua-wt/task-005/src;.../tests/unit;.../tests/integration" \
    "E:/industry-agent/.venv/Scripts/python.exe" -m pytest tests/unit \
    -o addopts="" -q -p no:cacheprovider --junitxml=.tmp/junit-unit.xml
634 passed in 7.65s
```

```xml
<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="634" ...>
```

### 2.4 `tests/integration` + `tests/e2e/test_turn_budget.py`

```bash
$ PYTHONPATH="E:/ua-wt/task-005/src;.../tests/integration;.../tests/e2e" \
    "E:/industry-agent/.venv/Scripts/python.exe" -m pytest tests/integration \
    tests/e2e/test_turn_budget.py -o addopts="" -q -p no:cacheprovider \
    --junitxml=.tmp/junit-integration.xml
175 passed, 1 warning in 12.07s
```

```xml
<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="175" ...>
```

警告是 `StarletteDeprecationWarning: Using httpx with starlette.testclient is deprecated`，
与本次改动无关（`tests/e2e/test_turn_budget.py` 用 `TestClient`）。

`tests/e2e/test_turn_budget.py` 是"走 `Runtime` 装配 + 跑 turn"的既有用例，本次改的
`_turn_deps` 正是它的必经之路：一条没红，说明默认配置（`context_window=0`）下装配链
行为未变。

### 2.5 Ruff

```bash
$ PYTHONPATH="E:/ua-wt/task-005/src" "E:/industry-agent/.venv/Scripts/python.exe" -m ruff check src tests
All checks passed!
```

### 2.6 mypy

```bash
$ PYTHONPATH="E:/ua-wt/task-005/src" "E:/industry-agent/.venv/Scripts/python.exe" -m mypy
Success: no issues found in 200 source files
```

### 2.7 变异自检（证明新断言不是空转）

两处临时改坏、跑完立即还原（还原后 `git diff` 与 §2.8 一致，`git status` 只有预期文件）：

| 变异 | 实测结果 |
|---|---|
| **A**：`application.py` 的 `context_window_tokens=self.settings.context_window` → `=0`（模拟"未接线"） | **2 failed**：`test_settings_window_reaches_the_agent_config`、`test_env_window_setting_reaches_the_agent_config`（`assert 0 == 4000`）；其余 3 passed |
| **B**：注释掉 `rebind` 里的 `self._meter = TokenMeter(...)`（模拟 TASK-004 的 N7 残留） | **2 failed**：`test_rebind_switches_the_window_for_following_turns`、`test_rebind_updates_derived_objects_together`（`assert None == 0.25`，即压力算不出来 = 窗口没进 meter）；其余 3 passed |

### 2.8 改动面

```bash
$ git status --short
 M src/universal_agent/agent/runtime/agent_loop/loop.py
 M src/universal_agent/platform/bootstrap/application.py
?? docs/development/tasks/TASK-005/
?? tests/integration/test_window_wiring.py
```

两个源码文件的 diff 原文见 `IMPLEMENTATION.md` §2。

## 3. 验收标准 ↔ 测试映射

| 验收标准（任务书 §13/§14） | 证据 | 位置 |
|---|---|---|
| §13.1 接线（字段） | `assert agent._config.context_window_tokens == _WINDOW` | `tests/integration/test_window_wiring.py:105` |
| §13.1 接线（行为） | `len(_summary_requests(fake)) == 1` / `len(_compaction_events(log)) == 1` / `result.error is None` | 同文件 `:112`、`:114`、`:110` |
| §13.1 端口到端口（`.env → load`） | `settings.context_window == _WINDOW` + `agent._config.context_window_tokens == _WINDOW` | `:125`、`:131` |
| §13.2 默认关闭：不压缩 | `_compaction_events(log) == []` / `fake.calls == 1` | `:166`、`:167` |
| §13.2 默认关闭：`estimate` 零调用（spy） | `assert calls == []` | `:165`（spy 定义 `:141-146`） |
| §13.2 默认关闭：配置字段为 0 | `agent._config.context_window_tokens == 0` | `:160` |
| §13.3 rebind 前：不压且 meter 无窗口 | `_summary_requests(fake) == []` / `_compaction_events(log) == []` / `context_pressure is None` | `:192`、`:193`、`:196` |
| §13.3 rebind 后：出现发前压缩 | `len(_summary_requests(fake)) == 1` / `len(_compaction_events(log)) == 1` | `:215`、`:216` |
| §13.3 meter 真的换了窗口 | `context_pressure == 0.75`（3000/4000；旧窗口下为 `None`） | `:219` |
| §13.3 重建的代价被如实钉住 | `agent._meter.snapshot().calls == 0`（累计量归零） | `:209` |
| §13.4 rebind 不劣化：`max_chars` 随 config | `agent._config.max_chars == 50_000` | `:249` |
| §13.4 rebind 不劣化：compactor 随 config | `agent._compactor is not old_compactor` + `threshold_chars == 30_000`（旧值 96_000） | `:252`、`:253` |
| §13.4 rebind 不劣化：`context` 随 config | `agent._context.max_chars == 50_000` | `:255` |
| §13.4 rebind 不劣化：meter 随 config | `record(1000)` 后 `context_pressure == 0.25` | `:258` |
| §14 禁区文件原样全绿 | 三组回归 30 项全 pass，文件未改（§2.1、§2.8） | — |
| §14 ruff / mypy | `All checks passed!` / `no issues found in 200 source files` | §2.5、§2.6 |
| §14 `DEPENDENCY` 未破 | `tests/architecture` 45 passed | §2.2 |
| §14 六份交付物 + 四态分列 | 见 §4 与 `HANDOFF.md` §1 | — |
| 变异自检（断言非空转） | A/B 各如期变红 2 条 | §2.7 |

## 4. 四态分列

| 项 | 状态 | 证据 |
|---|---|---|
| `tests/integration/test_window_wiring.py`（新增 5 项） | **PASS** | §2.1（35 含其中 5）、§2.7 |
| `tests/integration/test_presend_compaction.py`（4 项，未修改） | **PASS** | §2.1 |
| `tests/integration/test_context_budget.py`（15 项，未修改） | **PASS** | §2.1 |
| `tests/integration/test_compaction.py`（11 项，未修改） | **PASS** | §2.1 |
| `tests/architecture`（45 项，未修改） | **PASS** | §2.2 |
| `tests/unit`（634 项，含禁区 `test_token_estimate.py`、`test_llm_meter.py`） | **PASS** | §2.3 |
| `tests/integration` 全量 + `tests/e2e/test_turn_budget.py`（175 项） | **PASS** | §2.4 |
| `ruff check src tests` | **PASS** | §2.5 |
| `mypy`（200 文件） | **PASS** | §2.6 |
| 变异自检 A / B（还原后无残留） | **PASS** | §2.7 |
| `pytest tests`（**整个** `tests/`，含 `tests/e2e` 其余用例、`tests/plugins`） | **NOT_RUN** | 两次尝试均被工具层 "Hook operation cancelled" 中断，未拿到结果。已用 §2.3 + §2.4（unit 全量、integration 全量、`e2e/test_turn_budget.py`）替代覆盖本次改动路径；`tests/e2e` 其余用例（真机/网络相关）与 `tests/plugins` 未跑 |
| `python scripts/check.py`（项目总门） | **NOT_RUN** | 任务书 §14 只要求 ruff + mypy + 指定测试 + `tests/architecture`，均已单独执行 |
| 真实 provider 上的发前压缩效果 | **NOT_RUN（按设计不跑）** | 任务书 §5 非目标；归 P3 真机契约回放（DEC-002 §6.3） |
| 负数 `context_window` 的拒绝行为 | **NOT_RUN（不加，见 DESIGN §3.3）** | 既有 `_size()` 已拒绝；未为本任务新增校验，故无新用例 |
| 任何 BLOCKED 项 | **无** | 沙箱未阻止写文件 |

## 5. 失败与异常记录（如实）

1. **首轮两条自写断言错误**（不是产品缺陷，已修正后重跑）：
   - `test_rebind_switches_the_window_for_following_turns` 最初写 `context_pressure > 1.0`，
     假定累计两个 usage（1000 + 3000）。但 meter 在 rebind 时被**重建**（这正是被验证的行为），
     所以只剩本轮 3000 → 压力 0.75。修法：断言改为 `== 0.75`；**更严**（从"大于 1"变成精确值），
     不是放宽。
   - 同文件 `import asyncio` 未使用，ruff F401 前自行删除。
2. **按目录单独跑会撞上跨目录 import**（既有问题，与本改动无关）：
   `tests/integration/test_subagent.py` 需要 `from test_product import ...`（`test_product.py` 在
   `tests/e2e/`），`tests/unit/test_goal.py` / `test_todo.py` 需要 `test_agent_loop`（在
   `tests/integration/`）。这是仓库既有的"同级目录互引"写法，全仓一次跑（rootdir 收集）时不暴露。
   处理：给 `PYTHONPATH` 追加对应测试目录后跑（§2.3、§2.4），**未修改**这些文件。
3. **工具层噪声**：部分 pytest 命令收尾时附加"命令被安全策略拦截，但 Sandbox 未返回具体资源"。
   pytest 汇总行正常、junit `failures="0" errors="0"`，按 `AGENTS.md` §6 判绿。本次**未**观察到
   `SAFE_DELETE_BULK_CONFIRM_REQUIRED` 形态的退出码 1。
4. **`pytest tests` 全仓跑被中断**（§4 的 NOT_RUN），未以任何形式把它记为 PASS。

## 6. 剩余风险

1. **rebind 会清掉 meter 的累计量**（已确认无消费者，但这是"事实"而非"无风险"）：
   `snapshot()` 目前全仓无调用方；一旦有人接账单/成本面板，`rebind_agent` 每请求都会把
   累计值清零，表现为"费用一直是最后一条请求的量"。用例 `:209` 已把这个行为钉住，
   改的时候会红。
2. **窗口的语义依赖调用方**：`rebind_agent` 用 `self.settings.context_window`，若 Runtime 的
   `settings` 在运行期被替换（前端改配置）而 agent 已常驻，窗口会在**下一次 rebind** 才生效，
   当轮不生效。这是既有"每轮参数在边界更换"的设计，不是新问题，但值得记一句。
3. **声明了窗口的部署升级后行为变化**：`UA_LLM_CONTEXT_WINDOW` 从"只夹字符预算"变成
   "同时打开发前压缩"，会多一次摘要调用（正常路径）。见 `IMPLEMENTATION.md` §5。
4. **`Settings(context_window=-n)` 直接构造不经校验**（DESIGN §3.3）：实际影响是
   `-n > 0` 为假 → 等于关闭，fail-safe，不会算出负窗口。
5. **测试用 `Settings(...)` 直连**，`_clamp_budget` 那条生产路径只用"字段一致性"覆盖，
   没有在"窗口 4000 + 预算被夹到 4000"的组合下跑行为断言（DESIGN §3.2 说明为什么：
   两套阈值会撞在一起，归因不清）。这是一处**已知的覆盖空缺**，不是遗漏。
