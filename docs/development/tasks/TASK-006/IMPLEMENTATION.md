# IMPLEMENTATION · TASK-006

> 五个源文件 MODIFY、三个测试文件 ADD（严格在 `TASK.md §6` 的 write-set 内）。
> 未新增任何第三方依赖；`time` 是标准库。

---

## 1. 改动总览

| 文件 | 动作 | 行数 |
|---|---|---|
| `src/universal_agent/agent/kernel/exceptions/errors.py` | +`ErrorCode.TURN_TIMEOUT` | +3 |
| `src/universal_agent/agent/intelligence/routing/retry.py` | +`RetryPolicy.request_timeout_s`；`stream_with_retry` 套总时限 | +107 / −16 |
| `src/universal_agent/agent/runtime/agent_loop/loop.py` | +`AgentConfig.turn_timeout_s`；记 deadline；循环顶检查 | +44 |
| `src/universal_agent/platform/configuration/config.py` | +两个字段；+`_optional_seconds` | +34 |
| `src/universal_agent/platform/bootstrap/application.py` | `_turn_deps` 接线 | +7 |
| `tests/unit/test_retry_timeout.py` | ADD（7 条） | 新 |
| `tests/integration/test_turn_timeout.py` | ADD（6 条） | 新 |
| `tests/integration/test_timeout_wiring.py` | ADD（10 条，其中 5 条为参数化） | 新 |

`git status --porcelain` 除上述文件外无其它改动；`tests/architecture/**`、
`events.py`、`cancel.py`、`pyproject.toml`、既有五个禁区测试文件 **零改动**。

## 2. `errors.py`：新增错误码

`agent/kernel/exceptions/errors.py:74`

```python
TURN_STOPPED = "TURN_STOPPED"
# **只用于整轮总时限**。单次请求慢仍然是 `LLM_TIMEOUT`：两者的下一步不同 ...
TURN_TIMEOUT = "TURN_TIMEOUT"
UNKNOWN = "UNKNOWN"
```

位置按要求放在 `TURN_STOPPED` 之后、`UNKNOWN` 之前。属于 `ErrorCode` 闭集的
第 1 处扩展，已在 `DEC-003` 批准。

`grep -rn "TURN_TIMEOUT" src/` 的命中（`§16.3` 验收项）：

| 位置 | 语义 |
|---|---|
| `errors.py:74` | 错误码定义 |
| `loop.py:663` | `_drive` 循环顶产出 `turn/end.error.code` |
| `loop.py:652` | 注释（说明"取消优先后不是 TURN_TIMEOUT"） |
| `config.py:288 / 418` | env 名 `UA_TURN_TIMEOUT_S` 与注释，**不是**错误码 |

请求级路径（`routing/retry.py`）里 `TURN_TIMEOUT` **一次都没出现**——它只用
`LLM_TIMEOUT`。

## 3. `retry.py`：请求级总时限

### 3.1 策略字段

`agent/intelligence/routing/retry.py:31`

```python
class RetryPolicy(StrictModel):
    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 8.0
    request_timeout_s: float | None = None   # 单次流的总时长上限
```

### 3.2 `stream_with_retry` 的形状

关键点（完整代码见文件，这里只说结构）：

```
while True:                     # attempt 循环
    attempt += 1; emitted = False
    deadline = _deadline(policy.request_timeout_s)     # 每个 attempt 一个
    try:
        stream = open_stream()
        if deadline is None:
            async for chunk in stream:                 # 默认路径：与改动前逐字相同
                emitted = True; yield chunk
            return
        while True:
            item = await _next_before(stream, deadline)
            if item is None: return
            emitted = True; yield item
    except Cancelled:
        raise
    except _StreamTimedOut:
        if cancel is not None: cancel.raise_if_cancelled()   # 取消优先
        failure = AgentError(f"llm stream exceeded {…}s", code=ErrorCode.LLM_TIMEOUT,
                             retryable=True)
    except Exception as exc:
        failure = exc

    if emitted or not is_retryable(failure) or attempt >= policy.max_attempts:
        raise failure                                  # 既有闸门，一行没改
    …退避（`cancel.sleep` / `asyncio.sleep`）+ `on_retry` 上报…
```

结构性改动只有一处：原来"判定后立刻 raise"改成"先落到 `failure`，再走同一条闸门"。
这样超时错误与其它可重试错误**共享同一套语义**（`emitted` 优先、次数上限、可观测的
`llm/retry`），没有第二套重试逻辑。

### 3.3 两个私有辅助

`retry.py:114` `_deadline(timeout_s)`：`None` → `None`（**只看 `is None`**，不看真值）。

`retry.py:121` `_next_before(stream, deadline)`：

```python
remaining = deadline - time.monotonic()
if remaining <= 0:
    raise _StreamTimedOut

async def one() -> StreamChunk | None:
    try:
        return await stream.__anext__()
    except StopAsyncIteration:
        return None

try:
    return await asyncio.wait_for(one(), timeout=remaining)
except TimeoutError:
    if time.monotonic() < deadline:   # 流自己抛的 TimeoutError，不是我们的时限
        raise
    raise _StreamTimedOut from None
```

`_StreamTimedOut` 是模块私有的内部信号（`Exception` 子类），**不会**逃出本模块：
对外一律是 `AgentError(LLM_TIMEOUT)`。

### 3.4 `Compactor` 未改，但摘要流**同样受**请求级时限约束（有意接受）

`compact.py:128` 仍然是 `self._retry = retry or RetryPolicy(max_attempts=2, …)`——
也就是说 `Compactor` 自造的默认值只在**没人传**时才生效。而 `_compactor_for`
（`loop.py:183-191`）造它时传的是：

```python
return Compactor(
    threshold_chars=…, keep_chars=…,
    retry=config.retry,          # ← 生产接线后就是 Settings.llm_request_timeout_s 所在的那个 policy
)
```

`config.retry` 永远不是 `None`（`AgentConfig.retry` 有 `default_factory`），所以那个
`or` 不会落到自造分支：**配了 `UA_LLM_REQUEST_TIMEOUT_S` 之后，摘要流同样被这个总时限约束。**

这是**有意接受**的，不是漏配：摘要是一次真实的 LLM 调用，"持续吐字节、永不结束"的流
一样会挂死，一样要掐；掐掉之后 `_maybe_compact` 本来就有"本次放弃 + 冷却若干轮"的兜底。
默认 `None` 时不受任何影响（逐字一致）。`compact.py` 不在本任务 write-set 内，未改。

## 4. `loop.py`：整轮总时限

### 4.1 配置字段

`agent/runtime/agent_loop/loop.py:169`

```python
    turn_timeout_s: float | None = None   # 默认 None = 关闭；与 max_steps 是两个独立闸门
```

### 4.2 记录 deadline（`loop.py:405`）

```python
turn = self._log.last_turn() + 1
turn_timeout_s = self._config.turn_timeout_s
self._turn_deadline = None if turn_timeout_s is None else time.monotonic() + turn_timeout_s
```

属性在 `__init__`（`loop.py:267`）里初始化为 `None`：这样"默认路径不记 deadline"
是**可观察**的（`agent._turn_deadline is None`），T1 就钉在这个观察点上。

起点取 **turn 开始**（`turn = last_turn()+1` 之后）而不是 step 开始：
从"用户按下发送"到"最后一个 token 落盘"之间的压缩、排队、工具都算这一轮的账。

### 4.3 循环顶检查（`loop.py:650`）

`_drive` 的 `while` 第一条语句，**`_enter_step` 与 `step_start` 之前**：

```python
if self._turn_deadline is not None and time.monotonic() > self._turn_deadline:
    self._cancel.raise_if_cancelled()          # 取消优先：抛 Cancelled → ABORTED
    return TurnResult(
        turn=turn, reason=TurnEndReason.BLOCKED, steps=self._steps,
        text="".join(parts), usage=usage,
        error={"code": str(ErrorCode.TURN_TIMEOUT),
               "message": f"turn exceeded {self._config.turn_timeout_s}s (steps={self._steps})"},
    )
```

`raise_if_cancelled()` 抛出的 `Cancelled` 落到 `_drive` 最外层的 `except Cancelled`
（`loop.py:900` 附近），收成 `TurnResult(ABORTED, cancel_cause=…)`；那条路径本来就有，
一行未改。

## 5. `config.py`：两个 env 字段 + 归一化

字段（`config.py:114 / 117`）：

```python
turn_timeout_s: float | None = None          # UA_TURN_TIMEOUT_S
llm_request_timeout_s: float | None = None   # UA_LLM_REQUEST_TIMEOUT_S
```

`load()` 里（`config.py:287`）走同一个 helper：

```python
turn_timeout_s=_optional_seconds(merged.get("UA_TURN_TIMEOUT_S"), name="UA_TURN_TIMEOUT_S"),
llm_request_timeout_s=_optional_seconds(merged.get("UA_LLM_REQUEST_TIMEOUT_S"),
                                         name="UA_LLM_REQUEST_TIMEOUT_S"),
```

`_optional_seconds`（`config.py:415`）：

| 输入 | 结果 | 理由 |
|---|---|---|
| 缺失 / `""` / 纯空白 | `None` | 没配 = 关闭 |
| `<= 0`（`-1` / `0` / `0.0` / `-0.5`） | `None` | 手滑的 `0` 不得变成"所有请求秒失败" |
| 非数字（`abc`） | `ConfigError`（启动即失败） | 静默关闭一个"以为开着"的保护更难查 |
| 正数 | 原值 | |

## 6. `application.py`：唯一接线方向

`platform/bootstrap/application.py:978`（`_turn_deps` 里造 `AgentConfig` 的那一处，
与 `context_window_tokens` 同一个构造点）：

```python
turn_timeout_s=self.settings.turn_timeout_s,
retry=RetryPolicy(request_timeout_s=self.settings.llm_request_timeout_s),
```

`retry=` 只覆盖时间口径：`max_attempts/base_delay/max_delay` 走 `RetryPolicy` 的默认值，
与接线前 `AgentConfig.retry` 的默认完全一致 → 关闭时行为逐字相同。

`import` 新增一行：`from universal_agent.agent.intelligence.routing.retry import RetryPolicy`
（`application.py:47`）。它从 `platform/bootstrap`（RANK 8）指向 `agent/intelligence`
（RANK 1），顺流，`test_layering.py` 无新增逆流边。

## 7. 与 `§9 类与函数` 表的逐条对照

| 符号 | 计划 | 实际 |
|---|---|---|
| `ErrorCode.TURN_TIMEOUT` | ADD | ✅ `errors.py:74` |
| `RetryPolicy.request_timeout_s` | ADD | ✅ `retry.py:31` |
| `stream_with_retry` | MODIFY | ✅ 每 attempt 一个 deadline；超限 → `LLM_TIMEOUT`；`Cancelled` 直通 |
| `AgentConfig.turn_timeout_s` | ADD | ✅ `loop.py:169` |
| `Agent._run_turn` | MODIFY | ✅ 记 `self._turn_deadline`；`None` 时零成本 |
| `Agent._drive` | MODIFY | ✅ 循环顶检查；`BLOCKED + TURN_TIMEOUT` |
| `Settings.turn_timeout_s` / `llm_request_timeout_s` | ADD | ✅ `config.py:114/117` + `_optional_seconds` |
| `Runtime._turn_deps` | MODIFY | ✅ 两个字段接线 + `retry=RetryPolicy(request_timeout_s=…)` |

## 8. 明确没做的事（`§5 非目标`）

- 没动 `CancelToken` 语义（`cancel.py` 零改动）；
- 没动工具级超时（`ToolExecutor._guard`）；
- 没新增 `TurnEndReason` 取值（`events.py` 零改动）；
- 没新增第三个预算/计时器抽象，没有新依赖；
- 没动 `_MAX_RESIDENTS` 淘汰策略；
- 没做跨 turn 的累计运行预算；
- 没动 `AgentConfig.max_steps` 语义（T1 就是"5 步上限里只跑 2 步"的对照组）。

## 9. 代码风格

- `ruff check src tests`：All checks passed。
- `mypy src`：Success: no issues found in 200 source files。
- 注释一律写"为什么"（为什么不放在循环末尾、为什么不用 `asyncio.timeout`、
  为什么不把 0 当关闭），不写"这里做了什么"。

## 10. 已知取舍（只登记，不改代码）

1. **未吐 chunk 的请求级超时走既有重试闸门，总耗时上界是
   `max_attempts × request_timeout_s`（默认 `3 ×`）。**
   `_StreamTimedOut` 产出的是 `AgentError(LLM_TIMEOUT, retryable=True)`，随后过的是
   `emitted or not is_retryable(failure) or attempt >= max_attempts → raise` 这一道既有闸门
   （`retry.py:100`）。因此"一个 chunk 都还没出去"的那种卡住，会被重试；
   每次 attempt 重新计时，最坏情况整条流要花 `max_attempts × request_timeout_s`
   才会以 `LLM_TIMEOUT` 结束（默认 `max_attempts=3`，即 3 倍）。
   有意不特殊化：标了 `retryable=True` 却绕过闸门，等于让这个字段在本模块里撒谎；
   想要"只掐一次"，改法是一行——在 `_StreamTimedOut` 分支里直接 `raise failure`。
2. **压缩摘要与普通流共用同一个 `request_timeout_s`**（见 §3.4）：有意接受，不是漏配。
