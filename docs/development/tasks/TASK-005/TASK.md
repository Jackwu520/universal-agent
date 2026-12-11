# TASK-005 · 把 token 窗口接到生产装配链上

> 编号：TASK-005 · 分支 `task/task-005-window-wiring` · 工作树 `E:/ua-wt/task-005`
> 授权依据：`docs/development/decisions/DEC-002-token-window-optional.md`（APPROVED，口径 A）
> 前置：TASK-004 遗留 N6（生产装配未接 `context_window_tokens`）、N7（`rebind` 不重建 meter）

## 1. 目标

把已经在 `AgentConfig.context_window_tokens` 里实现好的"发前估算 + 提前压缩"接到
**生产装配链**上，让它从"只有测试能开"变成"真实启动能开"；并修掉 `rebind()` 换配置后
meter 残留旧窗口的问题（TASK-004 遗留 N6/N7）。

## 2. 背景

TASK-004 引入了 `AgentConfig.context_window_tokens`（0=关闭），刻意没有接 `Settings`，
以避免一次改两处。现在功能在产品里**不可达**：`Runtime` 造 Agent 时根本不会传这个字段。

## 3. 现状

- `application.py:_turn_deps()` 用 `AgentConfig(max_steps=..., max_chars=..., compact_at=...,
  compact_keep=...)` 造配置，**没有** `context_window_tokens`。
- `Settings.context_window: int = 0` 已存在，语义相同（0 = 未声明），目前只用于把
  `max_prompt_chars` 夹到不超过窗口。
- `Agent.rebind()` 在换 `config` 时会重建 `_compactor`、必要时重建 `_context`，但
  **不重建 `_meter`** → 窗口变化后 meter 仍拿旧窗口算压力。

## 4. 实现范围

1. `application.py`：在 `_turn_deps()` 的 `AgentConfig(...)` 里加
   `context_window_tokens=self.settings.context_window`，加注释说明"0 = 未声明，此时行为与
   引入该字段前一致"。
2. `loop.py` 的 `rebind()`：在 `if config is not None:` 块内重建 meter（与 `_compactor`
   同样的"换配置就换派生对象"模式）。注释必须写清取舍：**累计量（calls/tokens）会随每次
   请求重新累计**，当前无消费者；理由是"不能拿旧窗口算新请求的压力"。
3. 新增测试（见 §13）。

## 5. 非目标

- 不改 `_clamp_budget` 的夹取逻辑
- 不改 `Settings` 字段与其默认值
- 不改 `estimate()` 算法与 `_PRESEND_COMPACT_RATIO`
- 不改 `compaction` / `compact_at` / `compact_keep` / `max_chars` 的语义
- 不做 P3 的真实 provider 校准

## 6. 涉及文件（write-set，清单外一律不许动）

- `src/universal_agent/platform/bootstrap/application.py`
- `src/universal_agent/agent/runtime/agent_loop/loop.py`
- `tests/integration/test_window_wiring.py`（新建）
- `docs/development/tasks/TASK-005/{TASK,DESIGN,IMPLEMENTATION,TEST_REPORT,WALKTHROUGH,HANDOFF}.md`

**禁区**：`tests/integration/test_context_budget.py`、`test_compaction.py`、
`test_presend_compaction.py`、`tests/unit/test_token_estimate.py`、`tests/architecture/**`、
`tests/e2e/**`、`pyproject.toml`、`.env`、`AGENTS.md`、`docs/development/decisions/**`。

## 7. 类与函数

- `_turn_deps()`（MODIFY：一处参数）
- `Agent.rebind()`（MODIFY：一处重建）
- 不新增公开类/方法

## 8. 接口与数据结构

接线方向单一：`Settings.context_window` → `AgentConfig.context_window_tokens` →
`TokenMeter(context_window=...)`。**不得**反向或另开旁路（例如不要在 `Agent` 里直接读
`Settings`）。

## 9. 调用流程

`Runtime.agent()` / `rebind_agent()` → `_turn_deps()` → `AgentConfig(context_window_tokens=...)`
→ `Agent.__init__` / `Agent.rebind` → `TokenMeter`

## 10. 依赖关系

`application.py` 属于 `platform/bootstrap`（最上层），可以依赖 `agent/runtime`；反向不允许。
不得让 `loop.py` import `platform`。

## 11. 异常处理

无新增异常路径。`Settings.context_window` 的非法值（负数）在 `config.py` 已有校验的话不要
重复加；若没有，要说明为什么不在本任务处理。

## 12. 安全约束

不涉及设备/网络/真实 LLM。测试用 `FakeLlm` 与临时目录。

## 13. 测试要求（`tests/integration/test_window_wiring.py`，≥4 项）

1. **接线**：`Settings(context_window=4000)` 造出的 Agent，其发前检查按 4000 生效（可通过
   行为断言，也可通过 `agent._config.context_window_tokens == 4000` + 行为各一条）
2. **默认关闭**：`Settings()`（默认 0）→ 不压缩、`estimate` 不被调用（沿用 TASK-004 的 spy 手法）
3. **rebind 生效**：先用 0 造 Agent，再 `rebind(config=AgentConfig(context_window_tokens=4000, ...))`，
   后续 turn 出现发前压缩——证明 meter 真的换了窗口，不是沿用旧值
4. **rebind 不劣化**：同一测试里断言 0 → 4000 前后 `max_chars`/`compactor` 也随 config 更新
   （避免只改一半）

> 提示：可参考 `tests/e2e/test_turn_budget.py` 与 `tests/integration/test_presend_compaction.py`
> 的 Harness 写法，但**不要修改它们**。

## 14. 验收标准

- 上述 ≥4 项全绿
- 禁区文件原样全绿（尤其 `test_presend_compaction.py`、`test_context_budget.py`）
- `ruff check src tests`、`mypy` 通过
- 六份交付物齐备，`TEST_REPORT.md` 四态分列
- `DEPENDENCY` 未破：`tests/architecture` 全绿（说明没有新增反向依赖）

## 15. 交付要求

见派发消息"必须回报"。

## 16. 回滚方案

删 `_turn_deps` 里那一行参数 + `rebind` 里那两行重建 + 新测试文件；`AgentConfig` 字段保留
（默认 0 无副作用）。

---

## 17. 执行中的记录（实施 Agent 追加，不改上面原文）

- 任务书 §6 write-set 有两处"顺带"修改需要说明，均已留在 write-set 的两个源码文件内：
  1. `loop.py:162` 的 `AgentConfig.context_window_tokens` 注释原写"生产装配未接此字段
     （另开任务）"，本次接线后该句变成**假话**，改为"生产装配见 `platform/bootstrap` 的
     `_turn_deps`"。属同一文件内的注释同步，未改语义。
  2. `_turn_deps` 与 `rebind` 的新注释按协议 §10 记取舍。
- 任务书 §11 的"负数校验"：`config.py:_size()` 对 `UA_LLM_CONTEXT_WINDOW` 已做
  `value <= 0 → ConfigError`，即"从 `.env`/环境变量进来"的负数在加载期就被拒绝；
  `Settings(context_window=-5)` 这种**直接构造**在 Pydantic 层面不校验，但 `Settings`
  所有字段都是这个性质（`max_prompt_chars` 亦然），属既有口径，不是本任务引入的缺口，
  故不加校验（见 `DESIGN.md` §6）。
