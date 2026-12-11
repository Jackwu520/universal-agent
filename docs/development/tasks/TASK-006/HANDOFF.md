# HANDOFF · TASK-006

**状态：SUBMITTED**（验收权在主 Agent，本文件不写 ACCEPTED）

> 工作树：`E:/ua-wt/task-006` · 分支 `task/task-006-timeout` · 基线 `a772b1c`
> 全量：**1089 tests / 0 failures / 0 errors / 0 skipped**（基线 1066，新增 23 项）
> `ruff check src tests` 通过 · `mypy src` 通过（200 files）

---

## 1. 交付物

`docs/development/tasks/TASK-006/`：`TASK.md`（未改）· `DESIGN.md` · `IMPLEMENTATION.md` ·
`TEST_REPORT.md` · `WALKTHROUGH.md` · `HANDOFF.md`（本文件）。

## 2. 改了什么

| 文件 | 动作 | 要点 |
|---|---|---|
| `agent/kernel/exceptions/errors.py` | MODIFY | `+TURN_TIMEOUT`（`TURN_STOPPED` 后、`UNKNOWN` 前） |
| `agent/intelligence/routing/retry.py` | MODIFY | `+request_timeout_s`；`stream_with_retry` 每 attempt 一个总时限；`+_deadline` / `+_next_before` / `+_StreamTimedOut` |
| `agent/runtime/agent_loop/loop.py` | MODIFY | `+AgentConfig.turn_timeout_s`；`+self._turn_deadline`；`_run_turn` 记 deadline；`_drive` 循环顶检查 |
| `platform/configuration/config.py` | MODIFY | `+turn_timeout_s` / `+llm_request_timeout_s`；`+_optional_seconds`（缺失/空/`<=0` → `None`，非数字 → `ConfigError`） |
| `platform/bootstrap/application.py` | MODIFY | `_turn_deps` 两处接线（含 `retry=RetryPolicy(request_timeout_s=…)`）+ 一行 import |
| `tests/unit/test_retry_timeout.py` | ADD | 7 项（T4/T5/T6 单元层 + 3 项附加） |
| `tests/integration/test_turn_timeout.py` | ADD | 6 项（T1/T2/T3/T6/T9） |
| `tests/integration/test_timeout_wiring.py` | ADD | 10 项（T7/T8） |

禁区零改动：`tests/architecture/**`、`test_agent_loop.py`、`test_presend_compaction.py`、
`test_turn_stopping.py`、`test_token_estimate.py`、`test_window_wiring.py`、`pyproject.toml`、
`agent/kernel/types/cancel.py`、`agent/context/session/events.py`、`AGENTS.md`、
`docs/development/AGENT_HANDOFF_PROTOCOL.md`。

## 3. 主 Agent 七条定死事项的落实

| # | 要求 | 落实 |
|---|---|---|
| 1 | 整轮 `TURN_TIMEOUT`，请求级复用 `LLM_TIMEOUT`，不混用 | ✅ 请求级路径里 `TURN_TIMEOUT` 一次都没出现（`grep` 证据见 `IMPLEMENTATION.md §2`） |
| 2 | `TurnEndReason` 保持 7 元闭集，超时用 `BLOCKED` | ✅ `events.py` 零改动 |
| 3 | 检查点只在循环顶、`_enter_step` 之前 | ✅ `loop.py:650`，第一行判断 |
| 4 | 不用 `asyncio.wait_for` 包整个 `_drive` | ✅ 逐 chunk 用 `wait_for`，只 cancel 内部 task |
| 5 | `Cancelled` 最高优先 | ✅ 两处 `raise_if_cancelled()` + `except Cancelled: raise`；M3 实测红 |
| 6 | 默认必须关闭、逐字一致 | ✅ `is None` 判定（不用真值），T1 钉默认值；M2 实测红 |
| 7 | 接线只有 `Settings → AgentConfig`（`_turn_deps`） | ✅ 照 `context_window_tokens` 样板；`test_layering.py` 全绿 |

## 4. 与任务书 / 主 Agent 指示的偏差（请复核）

### 4.1 压缩摘要也受请求级时限约束 —— 任务书 §4.1 的说法与实际不符

任务书原文：「压缩用的 `Compactor` 自己构造 `RetryPolicy`（`compact.py:128`），默认
`request_timeout_s=None` ⇒ 不受影响。」

**事实**：`Compactor` 确实有自造默认值，但 `loop._compactor_for()`（`loop.py:184`）调
`Compactor(retry=config.retry)` 时把它替换掉了。因此生产接线后（`_turn_deps` 把
`Settings.llm_request_timeout_s` 放进 `AgentConfig.retry`），**摘要流同样被这个总时限约束**。

**我的处理**：没有绕过，也没有改 `compact.py`（不在 write-set 内）。判断是这**更好**：
摘要调用同样是 LLM 流，同样会挂死；超时后 `_maybe_compact` 本来就有"失败即放弃 +
冷却 3 轮"的兜底（`loop.py:475`），不会把 turn 拖死。

**影响面**：默认 `None` 时完全不受影响（逐字一致）；只有显式配置了
`UA_LLM_REQUEST_TIMEOUT_S` 才会连带约束摘要。

### 4.2 未吐 chunk 的超时会重试一次 —— 任务书有两种读法，我选了"走同一道闸门"

任务书 §4.1 说「超限 → 抛 `AgentError(LLM_TIMEOUT, retryable=True)`」，§13 说
「`emitted=True` 时向上抛给 `_drive`」。字面可以读成"超时立刻抛，一次都不重试"。

**实现**：超时错误与其它可重试错误**共享同一条既有闸门**
（`emitted or not retryable or attempt >= max_attempts → raise`）：
- `emitted=True` → 立刻抛（与任务书一致）；
- `emitted=False` → 在 `max_attempts` 内可重试，**每次 attempt 重新计时**。

理由：标了 `retryable=True` 却绕过闸门，等于让这个字段在本模块里撒谎；而"一个 chunk
都没出去时重发一次"是现有语义，超时没有理由成为例外。**代价**：最坏总时长变成
`max_attempts × request_timeout_s`（默认 3×）。如果你要"只抛一次"，改法是一行：
在 `_StreamTimedOut` 分支里直接 `raise failure`。

### 4.3 `_optional_seconds` 对非数字值抛 `ConfigError` —— 任务书未规定

任务书只规定了「缺失、空、`<= 0` → `None`」。我把 `abc` 这种写成"启动失败"
（与 `_size` / `_ratio` 同口径）：静默关掉一个用户以为打开了的保护，在日志里看不出来。
**如果你认为应该静默归 `None`，这是唯一需要撤销的判断。**

### 4.4 T4 的"无限吐 chunk"是每 10ms 一个，不是零间隔忙等

`wait_for` 需要在 chunk 之间拿到控制权。一个完全不让出事件循环的同步死循环，任何
asyncio 机制都打不断（这不是本实现的缺陷，是协作式调度的边界，已在
`DESIGN.md §6.4` 写明）。真实 adapter 走 `httpx` 异步读，不存在这种情况。

### 4.5 T1 的测法改过一次 —— 因为 M2 第一次没杀死任何东西

第一次做 M2（默认值改 `0.0`）时全绿：T1 当时**显式**传了 `turn_timeout_s=None`，
默认值从没被观察到。已改为"不传该字段、直接断言 `AgentConfig(...).turn_timeout_s is None`
+ 跑一个 2 步 turn"。修完 M2 精确杀死 T1。详见 `TEST_REPORT.md §6.1`。
**这是唯一一处我在写完之后回头改测试的地方**，没有改任何代码来迁就测试。

### 4.6 附加了 3 条任务书没要求的用例

默认 `RetryPolicy()` 无时限、"未吐 chunk 的超时可重试（重新计时）"、非数字 env 启动失败。
它们守住的是别人最容易改坏的三处。

## 5. 遗留与风险（不是没做完，是有意留在这里）

1. **turn 级超不打断正在进行的那一步**：一个 30s 的工具调用会把它那一步跑完，只保证
   "不再进入下一步"。要"到点即断"必须取消整个任务，代价见 `DESIGN.md §D3`。
2. **`_maybe_compact` 不可被 turn 时限打断**：它的耗时由请求级时限约束；若它吃光了整轮
   预算，第一个循环顶会以 `steps=0` 收尾（`TURN_TIMEOUT` 语义正确，只是"崩在哪一步"没有 step 可指）。
3. **API 层没有新增断言**：T9 选在 Agent 层（任务书允许）。`interfaces/api/app.py` 的
   `state.runners.pop` 与 `_evict_residents` 依赖的正是 `AgentStatus` 回 `IDLE`，这一点已被 T9 钉住。
4. **`live` 用例没跑**（无凭据）：真实网关下的超时行为**没有任何证据**，见
   `TEST_REPORT.md §7`。这是本任务最大的验证盲区——但假 adapter 已经把
   "流永不结束"这个最难伪造的形状覆盖了。
5. `ruff format --check` 未跑：基线本身有 44 个文件不符合，不在门禁内。

## 6. 复核建议（我建议按这个顺序看）

1. `loop.py:650` —— 检查点位置与"取消优先"那两行，是否就是你要的形态；
2. `retry.py:84` —— `_StreamTimedOut` 分支与共享闸门（对应 §4.2 的读法分歧）；
3. `config.py:415` —— `_optional_seconds` 的三种归一化；
4. `application.py:978` —— 接线是否只此一条；
5. `TEST_REPORT.md §5/§6` —— 四条变异与那两个"过程问题"；
6. `WALKTHROUGH.md §2` —— 一次真实超时 turn 的事件序列。
