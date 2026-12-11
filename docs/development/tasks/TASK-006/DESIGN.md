# DESIGN · TASK-006 超时总账：一次流 + 整个 turn

> 任务书：`TASK.md` · 决策：`DEC-003`（整轮 `TURN_TIMEOUT` / 请求级复用 `LLM_TIMEOUT`）
> 实施：`E:/ua-wt/task-006`，分支 `task/task-006-timeout`，基线 `a772b1c`

---

## 1. 要解决的问题

`CRITICAL_GAPS.md` §G10：工具层有超时，但**一次 LLM 流**和**整个 turn** 没有硬上限。

两个具体的坏结局：

1. **挂死**。`httpx.Timeout(120, connect=10)`（`providers/openai_compat.py:161`）管的是
   **单次读写**。一个持续吐字节、永不结束的流可以无限期挂着——每次读都有数据，
   `httpx` 的超时永远不触发。
2. **占满 resident 槽位**。`_evict_residents()` 只淘汰 `IDLE` 的 agent，而卡住的 turn
   让 `status` 永远停在 `RUNNING`。十几个"僵尸会话"就能把常驻名额吃光，之后所有新会话
   都在排队——现象是"服务好像活着但谁也用不了"。

**结论**：缺的不是"有没有超时"，而是两个**总时限**：

| 时限 | 颗粒度 | 超了以后 |
|---|---|---|
| `RetryPolicy.request_timeout_s` | 一次 attempt（从开流到流结束） | `AgentError(LLM_TIMEOUT, retryable=True)` |
| `AgentConfig.turn_timeout_s` | 整个 turn（从 `turn_start` 到最后一个 step） | `TurnResult(BLOCKED, error.code=TURN_TIMEOUT)` |

两者都必须走**正常收尾**：写 `step/end`（若已开步）→ 写 `turn/end{reason, error}` →
`_running=False` → `AgentStatus` 回 `IDLE`。不杀进程、不 `os._exit`、不截断日志。

## 2. 关键决策

### D1 错误码：整轮 `TURN_TIMEOUT`，请求级复用 `LLM_TIMEOUT`

依据 `DEC-003`（已批准）。**不新造第三个码**，也不把两者混用：

- `LLM_TIMEOUT` 的语义是"这一次请求没回来"，下一步是"再发一次"；
- `TURN_TIMEOUT` 的语义是"这一轮干的活太多/太慢"，下一步是"拆小任务或加预算"。

压成一个码，日志里就再也分不出"网关卡了"和"这一轮真的跑了七步"——那正是 N1
（`UNKNOWN` 混两种原因）的翻版。

`TurnEndReason` 保持 **7 元闭集**，超时用 `BLOCKED`：它不是新的"结束方式"，
而是"这一轮被挡住了"，与 `TURN_STOPPED`（策略叫停）、步数用尽（`UNKNOWN`）并列。
`events.py` **零改动**。

### D2 turn 检查点只放在循环顶、`_enter_step` 之前

位置（`loop.py:650`，`while` 的第一条语句）：

```python
while self._steps < self._config.max_steps:
    step = self._steps + 1
    if self._turn_deadline is not None and time.monotonic() > self._turn_deadline:
        ...  # 返回 BLOCKED + TURN_TIMEOUT
    # ← 检查点之后才是 _enter_step / step_start
```

理由是**配对**：此刻这一步还没有 `step/start`，所以"不进入新步"不留任何悬挂状态。
放到循环末尾或工具之后，就会在已经写了 `step/start` 的步上返回，只能补一个语义可疑的
`step_end`，日志从此对不上——而 `step/start ↔ step/end` 是修复期重放所依赖的契约。

### D3 请求级：不用 `asyncio.timeout()`，用"每个 chunk 一个 `wait_for`"

**必须先说清为什么"只在 chunk 之间查表"不够**：网关卡住时根本没有下一个 chunk，
`async for` 会永远等在那个 `__anext__` 上——查表逻辑一次都执行不到。所以必须
**主动打断正在等待的取数**。

最终实现（`routing/retry.py:121` `_next_before`）：每次 `__anext__()` 包一层
`asyncio.wait_for(..., timeout=deadline - monotonic())`。

为什么不是 `asyncio.timeout()`：

1. **它取消的是当前任务**（`task.cancel()`）。`asyncio.CancelledError` 会穿过 `_drive`
   里只捕 `Cancelled`（自定义）与 `Exception` 的处理器，直接逃出 `run_turn`，
   于是 `turn/end` 与 `step_end` 都不会写——违反"`turn/end` 必写"这条不变量。
   `wait_for` 只 cancel **它自己包出来的那个内部 task**，外层任务与配对逻辑毫发无损。
2. **它会把"用户取消"和"时间到了"混成同一个 `task.cancel()`**，靠 `uncancel()` 记账
   区分。而本项目的取消是**自定义 `Cancelled`（`BaseException`）+ `CancelToken.cause`**，
   两套机制叠在一起时，"谁先到"就说不清了，而 `DEC-003 §4.3` 要求取消无条件优先。
3. 顺带实测（`asyncio.timeout` 内 `raise` 一个自定义 `BaseException`）：它**不会**被
   改写成 `TimeoutError`。所以"会洗掉 `Cancelled`"这句话并不严格成立——不选它的
   真实理由是上面两条，不是这一条。

`wait_for` 超时会 cancel 内部 task，也就是把 `CancelledError` 抛进流的生成器，
生成器随之关闭——没有悬挂的流对象。

**两处细节**（都在代码注释里写明了理由）：

- `StopAsyncIteration` 收敛成 `None` 再穿过 `wait_for`，不赌 CPython 在"协程里抛
  `Stop*Iteration`"上的处理。
- 若流**自己**抛 `TimeoutError` 而时钟还没到截止点，不归因成超时（否则一个内部超时
  会被记成 `LLM_TIMEOUT + retryable=True`，白白多打一次）。

### D4 取消优先（两个层次都成立）

| 层次 | 做法 |
|---|---|
| 流 | `except Cancelled: raise` 原样上抛；`_StreamTimedOut` 分支先 `cancel.raise_if_cancelled()` 再抛 `LLM_TIMEOUT` |
| turn | 循环顶的 deadline 分支先 `raise_if_cancelled()`，再返回 `TURN_TIMEOUT`；抛出的 `Cancelled` 由 `_drive` 最外层收成 `ABORTED` |

即：**同时成立时，结果是 `aborted`**，`cancel_cause` 如实记录 `user/parent/...`。

### D5 默认关闭，且"0 与负数"不是"立刻超时"

- `RetryPolicy.request_timeout_s = None`、`AgentConfig.turn_timeout_s = None`：
  不记 deadline、不进计时分支。默认路径上与引入前**逐字一致**（`DEC-003 §6.3`
  与 `DEC-002` 口径 A 同一原则，见 `AgentConfig.context_window_tokens` 的写法）。
- 判定一律用 `is None`，**不用真值判断**：`if timeout:` 会让"配了 0"变成"关闭"，
  而 0 在语义上是"立刻超时"。用 `is None` 才能让 M2（默认值改成 `0.0`）真的红。
- 归一化放在**配置层**（`Settings._optional_seconds`）：缺失 / 空 / `<= 0` → `None`。
  非数字 → `ConfigError` 启动即失败（与 `_size` / `_ratio` 同口径），因为"静默关掉
  一个用户以为打开了的保护"比启动失败难查得多。

### D6 接线只有一条：`Settings → AgentConfig`

在 `platform/bootstrap/application.py:978` 的 `_turn_deps` 里接：

```python
turn_timeout_s=self.settings.turn_timeout_s,
retry=RetryPolicy(request_timeout_s=self.settings.llm_request_timeout_s),
```

`agent/runtime` **不许** import `Settings`：那会造成反向依赖，`tests/architecture/
test_layering.py`（RANK 6 → 8 的逆流边）会红。照 `context_window_tokens` 的样板做。

### D7 超时与重试的关系

`LLM_TIMEOUT` 标 `retryable=True`，然后走**同一条既有闸门**：
`emitted or not retryable or attempt >= max_attempts → raise`。

- 一个 chunk 都没发出去 → 可以重试，**每次 attempt 重新计时**（重开一条流，
  不是接着花上一条剩下的额度）；
- 已经推给 UI 的 token 收不回来，重试 = 重新生成 = 重复文本 → 直接抛。
  这条现有逻辑一个字没改。

## 3. 时序

```
run_turn → _run_turn
  turn = last_turn()+1
  self._turn_deadline = None if 未配置 else monotonic()+t      ← 新增
  turn_start → flush → _maybe_compact ←（这一步的时间也算在总账里，但不被打断）
  _drive:
    while steps < max_steps:
      step = steps+1
      [deadline 到了？] → 取消优先 → 否则 return BLOCKED/TURN_TIMEOUT   ← 新增
      _enter_step → steps=step → step_start
      build_request
      stream_with_retry(每 attempt 一个 deadline):
        _next_before: remaining<=0 → 超时
                      wait_for(anext, remaining) 超时 → _StreamTimedOut
        _StreamTimedOut → 取消优先 → AgentError(LLM_TIMEOUT, retryable=True)
      ↓
      step_end → tools → 下一个 step
  turn_end(reason, error) → flush → emit
```

## 4. 被否决的方案

| 方案 | 为什么不选 |
|---|---|
| `asyncio.wait_for(_drive(...))` 包整轮 | 取消整个任务 → 绕过 `step_end` 配对、可能把用户 `Cancelled` 洗成 `TimeoutError`（主 Agent 明确禁止） |
| 只在 chunk 之间查 `monotonic()` | 卡住时没有下一个 chunk，一次都查不到（D3） |
| 把 `turn_timeout_s` 做成跨 turn 的累计预算 | `DEC-003 §6.4` 明确另开决策 |
| 超时 = 杀掉进程 / 丢弃会话 | 违反"必须走正常收尾"，也让取消/崩溃恢复无从判断 |
| 新增第 8 个 `TurnEndReason` | 闭集，DEC-003 禁止 |
| 请求级也新增 `REQUEST_TIMEOUT` 码 | DEC-003 明确否决：语义与 `LLM_TIMEOUT` 完全重合 |
| 让 `Agent` 读 `Settings` | 反向依赖，laminar 测试红 |

## 5. 不变量（本设计必须保住的）

1. `turn/end` 在任何路径上都会被写：超时是**正常返回**，不是异常逃逸。
2. `step/start` 与 `step/end` 永远配对：超时那一步连 `start` 都没有。
3. `Cancelled` 永远优先：超时与取消同时成立 → `aborted`。
4. 默认路径零成本：`None` 时不记 deadline、不检查、不进计时分支。
5. 超时不绕过审批、不删数据、不改 `SessionLog` 结构。
6. 步数与时间是两个**独立闸门**，谁先到谁结束（`max_steps` 语义未动）。

## 6. 已知边界与取舍（如实记录）

1. **turn 级超时不打断"正在进行的那一步"**，只保证"不再进入下一步"。一个 30 秒的工具
   调用仍会把它那一步跑完（工具级超时由 `ToolExecutor._guard` 管，属另一个闸门）。
   想"到点即断"就必须取消整个任务，而 D3 已说明那条路的代价更大。
2. **`_maybe_compact` 不可被 turn 时限打断**。压缩发生在第一个 step 之前，它的耗时由
   **请求级**时限约束；若它吃掉了整轮预算，第一个循环顶的检查会以 `steps=0` 收尾。
3. **压缩摘要同样受请求级时限约束——这是有意接受的，不是漏配。**
   `_compactor_for`（`loop.py:183-191`）造压缩器时传的是 `retry=config.retry`；
   `compact.py:128` 的写法是 `self._retry = retry or RetryPolicy(max_attempts=2, …)`，
   非 `None` 的 `config.retry` 直接胜出，`Compactor` 自带的默认值只在没人传时才生效。
   于是生产上配了 `UA_LLM_REQUEST_TIMEOUT_S` 之后，**摘要流与普通流吃同一个
   `request_timeout_s`**。
   接受它的理由：摘要本身就是一次 LLM 调用，同样会"一直吐字节、永不结束"，卡住一样要掐；
   而它失败后的收尾路径本来就有兜底（`_maybe_compact` 放弃本次压缩并冷却若干轮），
   不会把整轮拖死。默认 `None` 时这条约束不存在，行为与引入前逐字一致。
4. **一个完全不让出事件循环的 adapter**（同步死循环、无 `await`）仍然打不断：
   任何 asyncio 机制都需要控制权回到事件循环。真实 adapter 走 `httpx` 的异步读，
   不存在这种情况；这条只影响"测试里怎么写假的无限流"。
5. `wait_for` 每个 chunk 一个内部 task：仅在**配置了** `request_timeout_s` 时才有这个开销
   （默认路径走原来的 `async for`，零额外对象）。
