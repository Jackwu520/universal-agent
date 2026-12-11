# TEST_REPORT · TASK-006

> 所有数字来自 `--junitxml` 的 `tests/failures/errors/skipped` 字段，不是终端最后一行。
> **没跑过的项一律标 `NOT_RUN`，没有一项写成 PASS。**

---

## 1. 命门命令原文

```bash
cd E:/ua-wt/task-006
export PYTHONPATH=E:/ua-wt/task-006/src
E:/industry-agent/.venv/Scripts/python.exe -m pytest tests -q -p no:cacheprovider --junitxml=.ua_task006.xml
E:/industry-agent/.venv/Scripts/python.exe -m ruff check src tests
E:/industry-agent/.venv/Scripts/python.exe -m mypy src
```

解释器与导入来源已核实（同一份命令里先验证，再跑测试）：

```
python -c "import universal_agent; print(universal_agent.__file__)"
→ E:\ua-wt\task-006\src\universal_agent\__init__.py      ← 指向本工作树，不是主仓
→ 3.13.14
```

## 2. 真实计数

| 时点 | tests | failures | errors | skipped |
|---|---|---|---|---|
| 基线（未改代码，`a772b1c` + 本工作树初始状态） | **1066** | 0 | 0 | 0 |
| 实施后（全量，`-m 'not live'` 生效） | **1089** | 0 | 0 | 0 |

差 23 = 新增 23 个用例项（`test_retry_timeout.py` 7 + `test_turn_timeout.py` 6 +
`test_timeout_wiring.py` 10，后者含 5 条参数化）。既有用例数未变，无跳过、无 xfail。

junit 头（实施后）：

```xml
<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="1089" time="118.479" …>
```

> 关于退出码：安全沙箱会拦截 pytest 清理临时目录后的一步，命令偶尔以非 0 退出但**并没有
> 失败的用例**。因此红绿一律以上面的 junit 字段为准，不引用退出码。

## 3. 静态检查

| 命令 | 结果 |
|---|---|
| `ruff check src tests` | PASS — `All checks passed!` |
| `mypy src` | PASS — `Success: no issues found in 200 source files` |
| `ruff format --check` | **NOT_RUN**（不在门禁内；基线本身有 44 个文件不符合，项目未强制） |

`tests/architecture/**` 全绿（含 `test_layering.py`：本次新增的
`platform/bootstrap → agent/intelligence/routing/retry` 是顺流边，无新增逆流边）。

## 4. 用例清单与任务书编号的对应

全部 **PASS**（均为真实执行）。

| 编号 | 用例 | 测试文件 :: 函数 | 结果 |
|---|---|---|---|
| T1 | 默认关闭：不记 deadline、多步 turn 正常完成、无 `TURN_TIMEOUT` | `integration/test_turn_timeout.py::test_no_turn_timeout_keeps_the_old_multi_step_path` | PASS |
| T2 | 整轮超时：`max_steps=5` + 每步 `sleep(0.1)` + `turn_timeout_s=0.15` → `BLOCKED` + `TURN_TIMEOUT`，`steps < 5` | `…::test_turn_is_blocked_with_turn_timeout_when_the_deadline_passes` | PASS |
| T3 | 超时不入新步：`step/start` 与 `step/end` 数量相等且都等于 `steps` | `…::test_the_step_that_times_out_never_opens` | PASS |
| T4 | 流总时限：无限吐 chunk 的流被掐断，`LLM_TIMEOUT` 在时限内抛出 | `unit/test_retry_timeout.py::test_endless_stream_is_cut_off_by_the_total_timeout`<br>`…::test_stalled_stream_without_any_chunk_is_cut_off` | PASS |
| T5 | 已吐 chunk 不重试：`max_attempts=3` 却只开了一次流 | `…::test_stream_that_already_emitted_is_not_retried` | PASS |
| T6 | 取消优先：流内取消（请求级时限武装着）→ `aborted`；循环顶同时成立 → `aborted` | `integration/test_turn_timeout.py::test_cancel_wins_over_the_request_deadline`<br>`…::test_cancel_beats_the_turn_deadline_at_the_loop_top`<br>`unit/test_retry_timeout.py::test_cancelled_stream_is_not_reported_as_a_timeout`<br>`…::test_cancel_that_arrived_with_the_deadline_wins` | PASS |
| T7 | 接线：`Settings(turn_timeout_s=30)` → `AgentConfig`；`UA_TURN_TIMEOUT_S=0.5` 经 `load()` 生效 | `integration/test_timeout_wiring.py::test_settings_turn_timeout_reaches_the_agent_config`<br>`…::test_settings_request_timeout_reaches_the_retry_policy`<br>`…::test_env_values_reach_the_agent_config`<br>`…::test_default_settings_keep_both_timeouts_off` | PASS |
| T8 | 非法值：`-1` / `0` / `0.0` / `-0.5` / `""` → `None` | `…::test_non_positive_or_blank_values_turn_the_timeout_off[5 组参数]` | PASS |
| T9 | resident 释放：超时后 `agent.status is AgentStatus.IDLE` | `integration/test_turn_timeout.py::test_agent_returns_to_idle_after_a_timeout` | PASS |

额外补的三条（任务书没有要求，但缺了就会漏掉一类回归）：

| 用例 | 守什么 | 结果 |
|---|---|---|
| `unit/test_retry_timeout.py::test_default_policy_has_no_total_timeout` | `RetryPolicy()` 默认 `None`，正常流照跑 | PASS |
| `…::test_timeout_before_any_chunk_is_retried_with_a_fresh_deadline` | 没吐过 chunk 的超时可重试，且第二次**重新计时** | PASS |
| `integration/test_timeout_wiring.py::test_a_garbage_value_fails_the_startup_instead_of_silently_disabling` | `UA_TURN_TIMEOUT_S=abc` 启动即失败 | PASS |

## 5. 变异自检（四条，全部真跑）

方法：就地改一处代码 → 跑三个新测试文件 → 还原 → `git diff` 确认还原干净
（`git status --porcelain` 只剩 write-set 内的 5 个 M + 3 个 ??）。

命令模板：

```bash
E:/industry-agent/.venv/Scripts/python.exe -m pytest \
  tests/unit/test_retry_timeout.py tests/integration/test_turn_timeout.py \
  tests/integration/test_timeout_wiring.py -q -p no:cacheprovider -o addopts=""
```

| 变异 | 期望 | 实测（红 = 失败的用例） | 结论 |
|---|---|---|---|
| **M1** 删掉循环顶的 deadline 检查（`if self._turn_deadline is not None and …` → 恒假） | T2、T3 红 | `test_turn_is_blocked_with_turn_timeout_when_the_deadline_passes`(T2)、`test_the_step_that_times_out_never_opens`(T3) → **2 failed, 21 passed** | ✅ 与期望完全一致，其余全绿 |
| **M2** `AgentConfig.turn_timeout_s` 默认改成 `0.0` | T1 红 | **第一次：0 failed（变异存活）→ 修了测试；第二次：**`test_no_turn_timeout_keeps_the_old_multi_step_path`(T1) → **1 failed, 22 passed** | ⚠️ 见 §6.1 |
| **M3** `stream_with_retry` 里把 `Cancelled` 也转成 `LLM_TIMEOUT` | T6 红 | `unit::test_cancelled_stream_is_not_reported_as_a_timeout`、`integration::test_cancel_wins_over_the_request_deadline` → **2 failed, 21 passed** | ✅ |
| **M4** `Settings` 不把 `<= 0` 归为 `None`（`return value`） | T8 红 | `test_non_positive_or_blank_values_turn_the_timeout_off[-1]` `[0]` `[0.0]` `[-0.5]` → **4 failed, 19 passed** | ✅（`[""]` 那条不红，原因见 §6.2） |

## 6. 变异过程中发现的两个问题（如实记录）

### 6.1 M2 第一次没能杀死任何用例 —— 测试是假的，已修测试

第一次 M2 结果是 `23 passed`。原因是 T1 **显式**传了 `turn_timeout_s=None`，
默认值从没被观察到；`_turn_deps` 也总是显式传 `Settings.turn_timeout_s`（默认 `None`）。
也就是说，当时那条"默认关闭"的断言其实在断言我自己传进去的值。

修法（改的是**测试**，不是代码）：

```python
# 现在 T1 直接造 AgentConfig，不传 turn_timeout_s，靠的就是默认值
config = AgentConfig(max_steps=5, retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0))
assert config.turn_timeout_s is None          # M2 让这一行立刻红
```

修完 M2 变成 1 failed（正好是 T1）。这条写在这里，是因为"默认关闭"是
`DEC-003 §6.3` 的核心承诺，而它当时**没有被任何测试守住**。

### 6.2 M4 的 `[""]` 参数不红，是正确的

`UA_TURN_TIMEOUT_S=""` 在变异下仍然回 `None`，因为空串在**进入** `value > 0` 判断之前
就已经 `return None` 了。这不是漏测，是那条输入本来就不经过被变异的代码路径。
T8 的其余四组（`-1/0/0.0/-0.5`）才是"`<= 0` 归一化"的守门人。

## 7. NOT_RUN 与原因

| 项 | 状态 | 原因 |
|---|---|---|
| `pytest -m live`（真实网关端到端） | **NOT_RUN** | 需要真实 LLM 凭据；默认 `addopts = -m 'not live'` 且 `live` 用例被收集策略排除在外。没有任何真实网关下的超时证据。 |
| API 层 resident 释放（`interfaces/api/app.py`） | **NOT_RUN** | T9 选了 **Agent 层**断言（任务书允许二者之一）。API 层交付路径（`state.runners.pop`）未新增断言，也未改动。 |
| `ruff format --check src tests` | **NOT_RUN** | 不在门禁内；基线有 44 个文件不符合该格式，跑它只会得到与本次改动无关的红。 |
| 前端 / 桌面端 | **NOT_RUN** | 本任务不涉及。 |
| 真实 120s 级超时行为 | **NOT_RUN** | 任务书明确禁止；所有超时用例用 0.05–0.3s 的真实小延时。 |

## 8. 返工记录（复核 `REWORK` 后）

复核结论 `REWORK`：代码本身没问题，两处**测试质量**缺陷。只改了测试与文档，`src/` 零改动。

### 8.1 原因与改法

| # | 缺陷 | 改法 |
|---|---|---|
| 1 | **T9 无鉴别力**：`test_agent_returns_to_idle_after_a_timeout` 只断言 `BLOCKED + IDLE`，而"步数用尽"同样写 `BLOCKED`、同样是 `IDLE`。把整轮超时关掉（`_turn_deadline` 恒 `None`）后它照样绿——它证明不了任何与超时有关的事（复核实测变异 M2 下 T9 存活）。 | 补三条只有真超时才成立的断言：`result.error is not None`、`result.error["code"] == str(ErrorCode.TURN_TIMEOUT)`、`0 < result.steps < 5`（不是跑满 `max_steps`）。 |
| 2 | **M5 下挂死而非失败**：删掉 `stream_with_retry` 的逐 chunk 超时后，`test_retry_timeout.py` 整文件挂死，5 条跑到 25s 被 shell `timeout` 掐掉（rc=124）。将来这块真回归，CI 是**卡住**而不是报错。 | 在 5 条"无限流 / 停滞流"用例体里，用 `async with asyncio.timeout(_TEST_CEILING_S)`（`_TEST_CEILING_S = 3.0`）包住被测的 await。**层次清楚**：测试级 3s 严格大于被测时限（0.2 / 0.1 / 0.1 / 0.1 / 0.05s），两者不会互相干扰；`test_cancelled_stream_is_not_reported_as_a_timeout` 不包（它走的是取消路径、立即抛，不会挂死，包了反而让"上限 > 被测 5s"不成立）。不新增依赖，未改 `pyproject.toml`。 |
| 3 | 文档口径：`DESIGN.md §6.3` / `IMPLEMENTATION.md §3.4` 把"摘要流受请求级时限约束"写成"偏差 / 默认不受影响"。 | 改写为明确结论：`_compactor_for` 传 `retry=config.retry`，`compact.py:128` 是 `retry or RetryPolicy(…)`，故配了 `request_timeout_s` 后摘要流同样受约束，且这是**有意接受**。另在 `IMPLEMENTATION.md §10` 登记"未吐 chunk 的请求级超时走既有重试闸门，总耗时上界 `max_attempts × request_timeout_s`（默认 3×）"。 |

改动的行：

- `tests/integration/test_turn_timeout.py::test_agent_returns_to_idle_after_a_timeout`（`:354-370` 附近，docstring + 4 条断言）
- `tests/unit/test_retry_timeout.py`：新增 `_TEST_CEILING_S = 3.0`（`_drain` 之后，`:98`）+ 5 处 `async with asyncio.timeout(_TEST_CEILING_S)`

### 8.2 返工后的真实计数（全量重跑，junit 口径）

| 时点 | tests | failures | errors | skipped |
|---|---|---|---|---|
| 返工后（全量） | **1089** | 0 | 0 | 0 |

用例数未变（没有新增用例，只加强了断言与加了测试级上限）。junit 头：

```xml
<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="1089" time="120.661" …>
```

`ruff check src tests` → `All checks passed!`；`mypy src` → `Success: no issues found in 200 source files`。

### 8.3 两个变异的新结果（都真跑，跑完 `git checkout` 还原并核对 `git status`）

| 变异 | 施加方式 | 期望 | 实测 |
|---|---|---|---|
| **M2** | `_run_turn` 里把 `self._turn_deadline` 恒置 `None` | T9 必红 | `pytest tests/integration/test_turn_timeout.py` → **3 failed, 3 passed**；T9 `test_agent_returns_to_idle_after_a_timeout` 红：`assert 'UNKNOWN' == 'TURN_TIMEOUT'`（T2、T3 同时红，符合预期）。**返工前该条存活，现在必红。** |
| **M5** | `_next_before` 去掉 `asyncio.wait_for`，退化为裸 `await stream.__anext__()` | 相关用例必红、**不再挂死** | `pytest tests/unit/test_retry_timeout.py` → **5 failed, 2 passed in 15.4s，rc=1**（返工前：5 条跑到 shell `timeout` 25s 被杀，rc=124）。5 条红分别卡在 `TimeoutError`：`test_endless_stream_is_cut_off_by_the_total_timeout`、`test_stalled_stream_without_any_chunk_is_cut_off`、`test_stream_that_already_emitted_is_not_retried`、`test_timeout_before_any_chunk_is_retried_with_a_fresh_deadline`、`test_cancel_that_arrived_with_the_deadline_wins`。 |

> "挂死"没有被写成"通过"：M5 下是**红**（`TimeoutError`），15 秒内结束，不是卡住。
