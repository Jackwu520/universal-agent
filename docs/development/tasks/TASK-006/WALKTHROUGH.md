# WALKTHROUGH · TASK-006

> 一次真实的、可复现的走查。数字与事件序列都是在本机跑出来的，不是设计稿上的示意图。

---

## 0. 先确认你在测自己的代码

```bash
cd E:/ua-wt/task-006
export PYTHONPATH=E:/ua-wt/task-006/src
E:/industry-agent/.venv/Scripts/python.exe -c "import universal_agent; print(universal_agent.__file__)"
# → E:\ua-wt\task-006\src\universal_agent\__init__.py     ← 必须指向工作树
```

主仓是 editable 安装，不设 `PYTHONPATH` 时 `import universal_agent` 会指到
`E:/industry-agent/src`——那样你测的根本不是这次改动。

---

## 1. 场景 A：默认配置（关闭）

```python
AgentConfig(max_steps=5, retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0))
# 注意：**没有** turn_timeout_s —— 这条走的就是默认值
```

走查要点：

1. `Agent.__init__` 把 `self._turn_deadline` 置 `None`（`loop.py:267`）。
2. `_run_turn` 里 `turn_timeout_s = self._config.turn_timeout_s` → `None`
   → `self._turn_deadline = None`（`loop.py:405`）。
3. `_drive` 循环顶：`self._turn_deadline is not None` 直接短路，**一次 `monotonic()`
   都不调用**。
4. `stream_with_retry`：`_deadline(None)` → `None` → 走原来那条
   `async for chunk in open_stream()`，没有 `wait_for`、没有额外 task。

实测（`test_no_turn_timeout_keeps_the_old_multi_step_path`）：

```
reason=completed  steps=2  error=None  llm calls=2  agent._turn_deadline=None
user/message → turn/start → step/start → assistant/message → tool/call → tool/start
→ tool/result → step/end → step/start → assistant/message → step/end → turn/end
```

与引入本字段之前逐字相同（`step/start == step/end == 2`，末条事件 `turn/end` 的
`data` 里没有 `TURN_TIMEOUT`）。

---

## 2. 场景 B：整轮超时（真实轨迹）

构造：`max_steps=5`、`turn_timeout_s=0.15`、每个 step 调一次 `nap` 工具（真睡 0.1s）。

实测输出（连跑三次都相同）：

```
reason: blocked steps: 1 error: {'code': 'TURN_TIMEOUT', 'message': 'turn exceeded 0.15s (steps=1)'}
status: idle deadline is None: False
llm calls: 1
  user/message
  turn/start
  step/start
  assistant/message
  tool/call
  tool/start
  tool/result
  step/end
  turn/end
```

逐行对应代码：

| 观察 | 代码位置 | 发生了什么 |
|---|---|---|
| `turn/start` 之后才有时钟起点 | `loop.py:405` | deadline = `monotonic() + 0.15` |
| 第 1 步进得去 | `loop.py:650` | 循环顶检查：`0.00 > deadline` 为假 |
| 第 1 步跑完（工具睡了 0.1s + 组装开销） | `_run_tools` → `step/end` | 此时已过 0.15s |
| 第 2 步**没有** `step/start` | `loop.py:650` | 循环顶检查为真 → 直接 `return`，连 `_enter_step` 都没调用 |
| `steps=1` | `TurnResult.steps=self._steps` | 没进来的那一步不计入 |
| `reason=blocked` | `TurnEndReason.BLOCKED` | 7 元闭集内，`events.py` 零改动 |
| `error.code=TURN_TIMEOUT` | `loop.py:663` | 整轮唯一的码；`turn/end.error` 原样落盘 |
| `status=idle` | `run_turn` 的 `finally: self._running = False` | resident 可以被 `_evict_residents()` 淘汰了 |

**关键收益**（G10 的原始症状）：这一轮从"永远 `RUNNING`"变成"1.0 秒内 `IDLE`"。
`_MAX_RESIDENTS` 策略一行没改——它本来就在工作，只是以前永远等不到 `IDLE`。

`step/start` 与 `step/end` 各 1 条，**配对完整**：超时那一步根本没开始，
所以不需要补任何 `step_end`（这正是不把检查点放在循环末尾的理由）。

---

## 3. 场景 C：请求级流超时

构造：`RetryPolicy(request_timeout_s=0.2)`，adapter 每 10ms 吐一个 chunk，永不结束。

```
t=0.00  开流（attempt 1）
t=0.01  chunk → emitted=True
…
t=0.20  _next_before: wait_for 到期 → _StreamTimedOut
        → 取消优先检查（令牌未取消）
        → AgentError("llm stream exceeded 0.2s", code=LLM_TIMEOUT, retryable=True)
```

因为它已经 `emitted=True`，重试闸门直接放行到 `raise`（**不重试**：重试等于重新生成，
UI 会看到重复文本）。异常落到 `_drive` 的 `except AgentError`（`loop.py:713` 附近）：
写 `assistant/message{interrupted}`（若有半截内容）→ `step_end("error")` →
`TurnResult(reason=ERROR, error.code=LLM_TIMEOUT)`。

若**一个 chunk 都没出去**就被掐断，则可以重试（`retryable=True` + `emitted=False`），
而且**每次 attempt 重新计时**——不是接着花上一条流剩下的额度。

---

## 4. 场景 D：取消优先

两条路径都验证过（`test_cancel_wins_over_the_request_deadline`、
`test_cancel_beats_the_turn_deadline_at_the_loop_top`）：

| 情形 | 结果 |
|---|---|
| 流里 `raise_if_cancelled()` 抛出 `Cancelled`，同时 `request_timeout_s` 武装着 | `reason=aborted`, `cancel_cause=user`, `error=None` |
| 循环顶：deadline 已过 **且** 令牌已取消 | `reason=aborted`（**不是** `TURN_TIMEOUT`） |

实现上的两处"抬头看一眼"：

- `retry.py:84` 的 `_StreamTimedOut` 分支：先 `cancel.raise_if_cancelled()`；
- `loop.py:652` 的 deadline 分支：同样先 `raise_if_cancelled()`。

取消是用户意志，压过任何时限（`DEC-003 §4.3`）。

---

## 5. 你自己怎么复现

```bash
cd E:/ua-wt/task-006
export PYTHONPATH=E:/ua-wt/task-006/src

# 三个新文件（含 T1–T9）
E:/industry-agent/.venv/Scripts/python.exe -m pytest \
  tests/unit/test_retry_timeout.py tests/integration/test_turn_timeout.py \
  tests/integration/test_timeout_wiring.py -q -p no:cacheprovider -o addopts=""

# 全量
E:/industry-agent/.venv/Scripts/python.exe -m pytest tests -q -p no:cacheprovider \
  --junitxml=.ua_task006.xml      # 看 junit 里的 failures/errors，别只看退出码
```

在真实会话里验证（不用改代码，只配 env）：

```bash
UA_TURN_TIMEOUT_S=0.5 UA_LLM_REQUEST_TIMEOUT_S=5 .venv/Scripts/python.exe -m universal_agent ...
# 然后看落盘日志：
grep -o '"TURN_TIMEOUT"' .ua/sessions/*.jsonl
grep -o '"reason":"blocked"' .ua/sessions/*.jsonl
```

`UA_TURN_TIMEOUT_S` 填 `0`、负数或空串都等于**关闭**（不是"立刻超时"）；
填非数字会启动失败——这是刻意的，见 `DESIGN.md §D5`。
