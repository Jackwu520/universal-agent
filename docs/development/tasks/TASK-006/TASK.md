# TASK-006 · turn / LLM 请求级超时（原 P1-03，G10）

> 编号：`TASK-006` · 对应计划项：`P1-03`（G10）· 授权：`DEC-003`（`DECISION_LOG` U-04）
> 派发日期：2026-12-11 · 派发人：主 Agent · 实施方式：隔离 worktree + 实施 Agent

---

## 1. 目标

给**一次 LLM 流**和**整个 turn** 各加一个**可配置的总时限**。超时必须走正常收尾：
写 `turn/end{reason=blocked, error.code=TURN_TIMEOUT|LLM_TIMEOUT}`、`AgentStatus` 回 `IDLE`，
让卡住的会话不再永久占住 resident 槽位。

**默认关闭**。不配置时行为与引入前**逐字一致**（与 `DEC-002` 口径 A 同一原则）。

## 2. 背景

`CRITICAL_GAPS.md` §G10：工具层有超时，但一次 LLM 流或整个 turn 没有硬超时；网关不返回时只能靠用户取消。
`_evict_residents()` 只淘汰 `IDLE` 的 Agent，卡住的 turn 让 `status` 永远停在 `RUNNING`，
resident 上限于是被一个个"僵尸会话"占满。

## 3. 现状（已核实，不是任务书假设）

| 事实 | 位置 | 意味着什么 |
|---|---|---|
| `httpx.Timeout(120, connect=10)` 已存在 | `providers/openai_compat.py:161` | **单次读写**有超时，已抛 `LLM_TIMEOUT` |
| `RetryPolicy` 只有 `max_attempts/base_delay/max_delay` | `agent/intelligence/routing/retry.py:22` | **没有总时限**：一个持续吐字节、永不结束的流可以无限期挂着 |
| `_drive` 的 `while` 循环无时间检查 | `agent/runtime/agent_loop/loop.py:624` | 整轮上限只有 `max_steps`，**没有时间维度** |
| `run_turn` 的 `finally` 会 `_running=False`、API 的 `finally` 会 `state.runners.pop` | `loop.py:372`、`interfaces/api/app.py:474` | 正常结束/异常结束的**释放路径已经存在**，缺的只是"让 turn 真的结束" |
| `TurnEndReason` 是 **7 元闭集** | `agent/context/session/events.py:174` | **不得新增第 8 个值**，超时用 `BLOCKED` |

**结论**：G10 缺的不是"有没有超时"，而是两个**总时限**。

## 4. 范围（必须做的事）

### 4.1 请求级总时限

- `RetryPolicy` 新增 `request_timeout_s: float | None = None`。
- `stream_with_retry` 每一次 attempt 套**总时长**上限（从 attempt 开始到流结束，不是每个 chunk）。
- 超限 → 抛 `AgentError(code=ErrorCode.LLM_TIMEOUT, retryable=True)`，复用已有错误码（`DEC-003`）。
- **必须尊重既有重试语义**：`emitted=True`（已经吐出过 chunk）时不得重试，直接抛——这条现有逻辑不动。
- **不得吞掉 `Cancelled`**：用户取消优先于超时，`Cancelled` 必须原样向上抛。
- 压缩用的 `Compactor` **会**继承这个时限：生产路径 `_compactor_for`（`agent/runtime/agent_loop/loop.py:181-186`）把 `retry=config.retry` 整个传进去，而 `compact.py:131` 是 `retry or RetryPolicy(...)`，所以配了 `request_timeout_s` 之后**摘要流同样受约束**。
  这是**可接受**的（摘要本身也是一次 LLM 调用，卡住同样要掐），但必须在 `DESIGN.md` 与 `IMPLEMENTATION.md` 写明，不许说成"不受影响"。
  > 更正记录：本句初版误写为"`Compactor` 默认 `request_timeout_s=None` ⇒ 不受影响"，由复核 Agent 查出与生产接线矛盾（`DEC-003` 之后的 `TASK-006` 复核问题 1）。代码无错，是任务书错。

### 4.2 turn 级总时限

- `AgentConfig` 新增 `turn_timeout_s: float | None = None`。
- turn 开始时记录 `time.monotonic() + turn_timeout_s`（`_run_turn`，`turn = self._log.last_turn() + 1` 附近）。
- **在每个 step 的入口处检查**（`_drive` 的 `while` 顶部，`step = self._steps + 1` 之后、`_enter_step` 之前）。
  超时则**不进入这一步**，直接返回：
  ```python
  TurnResult(turn=turn, reason=TurnEndReason.BLOCKED, steps=self._steps,
             text="".join(parts), usage=usage,
             error={"code": str(ErrorCode.TURN_TIMEOUT), "message": <说明用时与上限>})
  ```
- **必须在 `_enter_step` 之前检查**：那时还没有 `step_start`，因此**不存在** `step/start` 无 `step/end` 的悬挂配对问题。

### 4.3 错误码

- `ErrorCode` 新增 `TURN_TIMEOUT = "TURN_TIMEOUT"`，位置在 `TURN_STOPPED` 之后、`UNKNOWN` 之前。
- `retryable=False`（超时不是重试信号）。若代码里 `AgentError` 的 `retryable` 是构造参数，显式传 `False`。

### 4.4 生产接线

- `Settings` 新增两个字段（`platform/configuration/config.py`）：
  - `turn_timeout_s: float | None = None`，env `UA_TURN_TIMEOUT_S`
  - `llm_request_timeout_s: float | None = None`，env `UA_LLM_REQUEST_TIMEOUT_S`
  - 解析规则：缺失、空、`<= 0` 一律视为 `None`（关闭）。**负数和 0 不得被当成"立刻超时"**。
- `platform/bootstrap/application.py` 的 `_turn_deps` 把两者接到 `AgentConfig`；
  不得让 `Agent` 去读 `Settings`（否则 `agent/runtime` 反向依赖 `platform`）。

## 5. 非目标（明确不做）

1. **不改** `CancelToken` 语义、不把超时做成杀进程、不用 `os._exit`。
2. **不改** 工具级超时（`ToolExecutor._guard`）。
3. **不新增** `TurnEndReason` 取值。
4. **不新增** 第三个预算/计时器抽象；不引入新依赖。
5. **不改** `_MAX_RESIDENTS` 淘汰策略（超时让它自然变 `IDLE` 就够了）。
6. **不做** 跨 turn 的累计运行预算（`DEC-003 §6.4` 明确另开决策）。
7. **不改** `AgentConfig.max_steps` 语义：步数上限与时间上限是**两个独立闸门**，谁先到谁结束。

## 6. 涉及文件（write-set，只许动这些）

| 文件 | 动作 |
|---|---|
| `src/universal_agent/agent/kernel/exceptions/errors.py` | MODIFY：+1 行 `TURN_TIMEOUT` |
| `src/universal_agent/agent/intelligence/routing/retry.py` | MODIFY：`RetryPolicy.request_timeout_s` + `stream_with_retry` 套总时限 |
| `src/universal_agent/agent/runtime/agent_loop/loop.py` | MODIFY：`AgentConfig.turn_timeout_s` + 记录 deadline + 循环顶检查 |
| `src/universal_agent/platform/configuration/config.py` | MODIFY：`Settings` 两个字段 + env 解析 |
| `src/universal_agent/platform/bootstrap/application.py` | MODIFY：`_turn_deps` 接线 |
| `tests/unit/test_retry_timeout.py` | **ADD** |
| `tests/integration/test_turn_timeout.py` | **ADD** |
| `tests/integration/test_timeout_wiring.py` | **ADD** |
| `docs/development/tasks/TASK-006/*.md` | **ADD**：六份交付物 |

## 7. 禁区（改了就判 REJECTED）

- `tests/architecture/**`（尤其 `test_layering.py`）——分层是机器守的，不许为了过测试去改规则。
- `tests/integration/test_agent_loop.py`、`tests/integration/test_presend_compaction.py`、
  `tests/unit/test_turn_stopping.py`、`tests/unit/test_token_estimate.py`、`tests/integration/test_window_wiring.py`
  —— 既有断言一个字都不许改；它们红了说明你改坏了。
- `pyproject.toml`（不许加依赖、不许改 `addopts`、不许改 `markers`）。
- `src/universal_agent/agent/kernel/types/cancel.py`。
- `src/universal_agent/agent/context/session/events.py`（`TurnEndReason` 闭集）。
- `AGENTS.md`、`docs/development/AGENT_HANDOFF_PROTOCOL.md`。

## 8. 模块职责

| 模块 | 职责 | 不负责 |
|---|---|---|
| `agent/intelligence/routing/retry.py` | 判定"这次流是否超时"并转成 `LLM_TIMEOUT` | 不知道 turn 的存在；不做退避之外的时间管理 |
| `agent/runtime/agent_loop/loop.py` | 判定"这一轮是否超时"并产出 `TurnResult` | 不关心 HTTP 细节；不重试超时 |
| `platform/configuration/config.py` | 把 env 解析成可信配置 | 不做业务判断 |
| `platform/bootstrap/application.py` | 唯一接线方向 `Settings → AgentConfig` | 不含任何超时逻辑 |

## 9. 类与函数

| 符号 | 动作 | 契约 |
|---|---|---|
| `ErrorCode.TURN_TIMEOUT` | ADD | `StrEnum` 成员，值 `"TURN_TIMEOUT"` |
| `RetryPolicy.request_timeout_s` | ADD | `float \| None = None`；`None`=不限 |
| `stream_with_retry` | MODIFY | 每 attempt 一个总时限；超限抛 `LLM_TIMEOUT`；`Cancelled` 直通 |
| `AgentConfig.turn_timeout_s` | ADD | `float \| None = None`；`None`=不限 |
| `Agent._run_turn` | MODIFY | 记录 `self._turn_deadline: float \| None`（`None` 时零成本） |
| `Agent._drive` | MODIFY | 循环顶检查 deadline；超时返回 `BLOCKED + TURN_TIMEOUT` |
| `Settings.turn_timeout_s` / `llm_request_timeout_s` | ADD | `float \| None`；env 解析见 §4.4 |
| `Runtime._turn_deps` | MODIFY | 两个字段接到 `AgentConfig`；`retry=RetryPolicy(request_timeout_s=...)` |

## 10. 接口与数据结构

```python
class ErrorCode(StrEnum):
    ...
    TURN_STOPPED = "TURN_STOPPED"
    TURN_TIMEOUT = "TURN_TIMEOUT"   # 仅整轮总时限
    UNKNOWN = "UNKNOWN"

class RetryPolicy(StrictModel):
    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 8.0
    request_timeout_s: float | None = None   # 单次流的总时长上限

@dataclass
class AgentConfig:
    ...
    turn_timeout_s: float | None = None      # 整轮总时长上限
```

`turn/end` 写法不变，只是 `error.code` 可能取 `TURN_TIMEOUT`：

```json
{"type": "turn/end", "data": {"reason": "blocked",
  "error": {"code": "TURN_TIMEOUT", "message": "turn exceeded 30.0s (steps=7)"}}}
```

## 11. 调用流程

```
run_turn → _run_turn
  turn = last_turn()+1
  self._turn_deadline = monotonic()+t if t else None      # 新增
  turn_start → _maybe_compact → _drive
    while steps < max_steps:
      step = steps+1
      if deadline and monotonic() > deadline:              # 新增，必须在 _enter_step 之前
          return TurnResult(BLOCKED, error=TURN_TIMEOUT)
      _enter_step → step_start → build_request
      stream_with_retry:                                   # 每次 attempt 套总时限
          attempt 开始计时；超限 → AgentError(LLM_TIMEOUT, retryable=True)
          emitted 过则不再重试（既有逻辑）
      → step_end → tools → 循环
  turn_end(reason, error) → flush → emit
```

## 12. 依赖

- 依赖已完成：`TASK-004`（token 预算）、`TASK-005`（`_turn_deps` 接线模式，照它的写法做）。
- 不新增第三方依赖。`time.monotonic()` 与 `asyncio.timeout()`（3.11+）可用；项目已是 3.13。
- 若用 `asyncio.timeout()`，**必须**确认：`Cancelled`（自定义 BaseException）不被误转成 `TimeoutError`。

## 13. 异常处理

| 情形 | 正确行为 |
|---|---|
| 流总时限到 | `AgentError(LLM_TIMEOUT, retryable=True)`；`emitted=True` 时向上抛给 `_drive` 的 `except AgentError` 分支（写 `step_end("error")`） |
| turn 总时限到 | `TurnResult(BLOCKED, TURN_TIMEOUT)`；**不进入新 step**，因此无 `step_end` 需要补 |
| 超时与取消同时 | **取消优先**：`Cancelled` 在任何路径都先于超时被识别并向上抛 |
| 超时参数为 `None` | 零开销：不记录 deadline、不检查、`stream_with_retry` 不进计时分支 |
| 超时参数为负/0 | 在 `Settings` 解析层就归为 `None`，不得表现为"立刻超时" |
| 超时发生在 `_maybe_compact` | 属 turn 级；压缩已完成的部分不回滚（与现有压缩失败语义一致） |

## 14. 安全

- 超时**不得**绕过审批：`TURN_TIMEOUT` 只是结束 turn，不得使任何 `WRITE` 操作变成"已批准"。
- 超时**不得**删数据、不得截断 `SessionLog`：只写 `turn/end`。
- 不得把超时做成"静默重来"：用户必须能从 `turn/end` 与日志看出这一轮是被时间掐掉的。

## 15. 测试（必须真跑）

| 编号 | 用例 | 断言要点 |
|---|---|---|
| `T1` | `turn_timeout_s=None` 基线 | 不记录 deadline；多步 turn 正常完成；无 `TURN_TIMEOUT` |
| `T2` | 整轮超时 | `max_steps=5` + 每步慢 `sleep(0.05)` + `turn_timeout_s=0.08` → `BLOCKED` 且 `code==TURN_TIMEOUT`，`steps < 5` |
| `T3` | 超时不入新步 | 超时那一步**不产生** `step/start`；全事件序列 `step/start` 与 `step/end` 数量相等 |
| `T4` | 流总时限 | 假 adapter 无限吐 chunk → `LLM_TIMEOUT` 在时限内抛出，不挂死 |
| `T5` | 已吐 chunk 不重试 | `emitted=True` 后超时 → 不重试（`max_attempts` 不消耗） |
| `T6` | 取消优先 | 超时与 `cancel` 同时 → 结果是 `aborted`，不是 `TURN_TIMEOUT` |
| `T7` | 接线 | `Settings(turn_timeout_s=30)` → `AgentConfig.turn_timeout_s == 30`；`UA_TURN_TIMEOUT_S=0.5` 经 `load()` 生效 |
| `T8` | 非法值 | `UA_TURN_TIMEOUT_S=-1` / `"0"` / `""` → `None` |
| `T9` | resident 释放 | 超时后 `agent.status is AgentStatus.IDLE`（API 层或 Agent 层任一处断言即可） |

- `T2`/`T4` 允许用真实 `asyncio.sleep(0.05)` 级别的小延时，**禁止**用真实 120s。
- 全量必须全绿；`tests/architecture` 必须全绿。
- `ruff` + `mypy` 必须过。

## 16. 验收标准

1. `T1`–`T9` 全绿，且**每条断言在变异下会红**（见 §17）。
2. 默认配置下全量用例数与 `main` 一致（除新增用例），既有断言零改动。
3. `grep -rn "TURN_TIMEOUT" src/` 命中仅两处语义：错误码定义 + `_drive` 使用；**请求级路径不得出现它**。
4. `turn/end` 的 `reason` 仍是 7 元闭集内的 `blocked`，`events.py` 零改动。
5. 六份交付物齐全，`TEST_REPORT.md` 如实区分 PASS/FAIL/NOT_RUN，**没跑的不许写 PASS**。

## 17. 变异自检（实施 Agent 必须自己做，并在 `TEST_REPORT.md` 记录结果）

| 变异 | 期望 |
|---|---|
| M1：删掉循环顶的 deadline 检查 | `T2`、`T3` 红，其余绿 |
| M2：把 `turn_timeout_s` 默认改成 `0.0` | `T1` 红（基线被破坏） |
| M3：`stream_with_retry` 里把 `Cancelled` 也转成 `LLM_TIMEOUT` | `T6` 红 |
| M4：`Settings` 不把 `<=0` 归为 `None` | `T8` 红 |

## 18. 交付物（六份，缺一判 REJECTED）

`docs/development/tasks/TASK-006/`：
`TASK.md` · `DESIGN.md` · `IMPLEMENTATION.md` · `TEST_REPORT.md` · `WALKTHROUGH.md` · `HANDOFF.md`

`TEST_REPORT.md` 必须含：命门命令原文 · 真实计数（`tests/failures/errors/skipped`）· 四条变异各自的红/绿明细 · `NOT_RUN` 项及其原因。

## 19. 回滚方案

两处字段默认 `None`，删掉检查与接线即回到当前行为；
`ErrorCode.TURN_TIMEOUT` 可保留（无引用即无害），也可随任务一并回退。
