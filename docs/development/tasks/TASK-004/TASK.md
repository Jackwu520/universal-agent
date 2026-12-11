# TASK-004 — 发请求前就用 token 估算触发压缩（P1-02 / 缺口 G7）

> 状态：SUBMITTED（2026-12-11）· 分支 `task/task-004-token-estimate` · 工作树 `E:/ua-wt/task-004`
> 授权依据：`docs/development/decisions/DEC-002-token-window-optional.md`（APPROVED，口径 A）
> 本文件与派发时的任务书一致，未作变更。

## 1. 目标

把"压缩"从"等上游 400 再压"提前到"发请求前就算出要压"。同时**默认行为必须零变化**：
只有显式声明 token 窗口才启用。

## 2. 背景

`TokenMeter` 目前是死代码（全仓无调用方），上下文实际由字符预算控制
（`max_chars` / `compact_at` / `compact_keep`）。用户已批准口径 A（`DEC-002`）：
字符为默认，token 窗口可选叠加。

## 3. 现状

- `_drive`：`messages = self._messages(spec)` → `request = self._llm.build_request(...)` →
  流式请求；`except AgentError` 里若 `CONTEXT_OVERFLOW` 且未重试过 → `force=True` 压缩后重来
  （`overflow_retried` 开关）。
- `usage` 在 `_drive` 内累加（`usage = usage + folded.usage`），`folded.usage` 是单步用量，
  可作为锚点。
- `_maybe_compact(spec, turn, *, force=False) -> bool`：返回是否真的压掉了东西。

## 4. 实现范围

**A. `meter.py`** 新增 `estimate(self, messages, tools=()) -> int`：

- 字符启发式 + 保守系数：`ceil(total_chars / _CHARS_PER_TOKEN)`，`_CHARS_PER_TOKEN = 2.5`
- 每条消息 +4 token 固定开销；每个 tool schema 按 `name + description + 参数 JSON` 折算
- 锚点校正：`last_prompt_tokens > 0` 时取 `max(启发式, last_prompt_tokens)`
- 纯函数，不修改 `_snapshot`，不新增依赖

**B. `loop.py`**

1. `AgentConfig.context_window_tokens: int = 0`（0 = 关闭，字段带注释）
2. `Agent.__init__` 建 `self._meter = TokenMeter(context_window=... or None)`
3. `folded.usage` 到手后 `self._meter.record(folded.usage)`
4. `_drive` 里 `build_request` 之前插入发前检查（`window <= 0` 完全跳过；
   `estimate > window*0.9` 且本 turn 未强制过 → `_maybe_compact(force=True)` → 重建 messages）
5. 不改 `_maybe_compact` / `Compactor` / `_messages` 的任何语义

## 5. 非目标（明确不做）

- 不改 `max_chars` / `compact_at` / `compact_keep`
- 不改 `_messages()` 的字符裁剪与 `context/trimmed` 事件
- 不把 `context_window_tokens` 接到 `Settings` / 生产装配（另开任务）
- 不做真实 token 计数、不引依赖
- 不改 `TurnEndReason`、错误码、`SessionLog` 事件格式

## 6. 涉及文件（write-set）

- `src/universal_agent/agent/intelligence/contracts/meter.py`
- `src/universal_agent/agent/runtime/agent_loop/loop.py`
- `tests/unit/test_token_estimate.py`（新建）
- `tests/integration/test_presend_compaction.py`（新建）
- `docs/development/tasks/TASK-004/{TASK,DESIGN,IMPLEMENTATION,TEST_REPORT,WALKTHROUGH,HANDOFF}.md`

**禁区**：`tests/integration/test_context_budget.py`、`tests/integration/test_compaction.py`、
`tests/unit/test_llm_meter.py`、`tests/architecture/**`、`pyproject.toml`、`.env`、`AGENTS.md`、
`docs/development/decisions/**`。

## 7. 模块职责

- `agent/intelligence/contracts/meter.py`：token 记账、上下文压力、发前保守估算。只依赖
  `contracts/types.py`，不得反向依赖 `runtime`。
- `agent/runtime/agent_loop/loop.py`：turn 主循环；在装配消息与构造请求之间插入一次
  可选的门槛判断，判定"这次要不要先压"。
- `tests/unit/test_token_estimate.py`：`estimate` 的纯函数契约。
- `tests/integration/test_presend_compaction.py`：发前检查的端到端契约。

## 8. 类与函数

- `TokenMeter.estimate`（ADD，唯一新增公开方法）
- `AgentConfig.context_window_tokens`（ADD 字段）
- `Agent.__init__` / `Agent._drive`（MODIFY，最小改动）

## 9. 接口与数据结构

`estimate(messages: Sequence[Message], tools: Sequence[ToolSchema] = ()) -> int`。
入参复用既有 `Message` / `ToolSchema`，不新造类型；返回值 `int`，不得返回浮点或 `None`。

## 10. 调用流程

`_messages()` → 【发前检查：`estimate` → 必要时 `force` 压缩 → 重建】 → `build_request()`
→ `stream_with_retry()`

## 11. 依赖关系

`meter.py` 只依赖已有的 `Message` / `ToolSchema` / `Usage`；`loop.py` 新增
`agent.intelligence.contracts.meter` 的 import（原本未 import `TokenMeter`）。

## 12. 异常处理

- `estimate` 不得抛异常（纯计算）；万不得已的异常必须被吞掉并 fail-open
- 强制压缩失败（`_maybe_compact` 返回 False 或内部已捕获）→ 照常发送，不重试、不循环

## 13. 安全约束

不执行真实设备/网络/LLM；测试全用 `FakeLlm`。

## 14. 测试要求（两个文件，共 ≥6 项）

`tests/unit/test_token_estimate.py`：单调性、tools 成本、锚点校正、纯函数
`tests/integration/test_presend_compaction.py`：零配置回归、启用后提前压、压缩失败不阻塞

## 15. 验收标准

- ≥7 项测试全绿
- `test_context_budget.py`、`test_compaction.py`、`test_llm_meter.py` 原样全绿（不修改）
- `ruff check src tests`、`mypy` 通过
- `context_window_tokens=0` 时 `estimate` 一次都不被调用（测试证明）
- 六份交付物齐备，`TEST_REPORT.md` 四态分列

## 16. 交付要求

`git diff --stat main...HEAD`、验收标准 ↔ 测试函数/断言行号映射、三条命令原始输出（含
import 路径证明）、六份交付物路径 + PASS/NOT_RUN 清单、剩余风险、结论（SUBMITTED / BLOCKED）。
