# SPEC：agent/tools — 工具的定义、注册、执行与权限接线

> 源码快照 2026-12-11 · 9 个模块文件（含 builtin 5 个）· 依赖：kernel/llm/policy/execution/tools；不得依赖 runtime。
> agent_readiness 判定：Tool System 是"最成熟的一层"（9 V / 1 I）。

---

## 1. 模块目标
把能力定义为 `ToolDefinition`，经注册表暴露给模型，经唯一执行器完成"校验 → 拦截 → 权限 → 执行 → 校验 → 拦截 → 落盘"流水线，结果归一为 `ToolOutcome`。

## 2. 职责范围
- `ToolDefinition`（name + 描述 + pydantic 参数模型 + 危险等级 + 世界标签，绑定注册）
- `ToolRegistry`（register/extend/subset/unregister/schemas）
- `ToolExecutor`（唯一权限判定调用点 + 10 步流水线 + 批量并发 fail-closed）
- `stages`（pre/post 载荷）、`spill`（大输出落盘）
- builtin：files / shell / todo / goal / task（子代理）

## 3. 非职责范围
- 不自己拼路径（必须走 execution）
- 不在工具实现里 `if dangerous: ask_user()`（权限在执行器统一判定）
- 不知道 Agent Loop 与产品宿主

## 4. 当前实现（源码核实）
文件：`types.py`（ActionStatus 五态 / ActionResult / ToolImage / ToolOutcome / ToolContext / ToolDefinition.schema）、`registry.py`（ToolRegistry / sanitize_tool_name）、`executor.py`（ToolExecutor 流水线）、`stages.py`（ToolCallStage / ToolResultStage）、`spill.py`（SpillStore / SpillRef）、`builtin/__init__.py`（build_default_tools）、`builtin/{files,shell,todo,goal,task}.py`。

测试：`test_tools.py`（最厚，含参数校验/路径监狱/审批/超时取消/批量并发）、`test_stages.py`(7)、`test_spill.py`、`test_todo.py`、`test_goal.py`、`test_subagent.py`(4)、`test_web_fetch_tool.py`。

## 5. 目标能力
保持流水线不变；**补生产 stage handler**（G6/P1）——把路径监狱 / danger 判定挂到 `tools/pre-execute`，审计挂到 `tools/post-execute`。工具按需发现与自动替代列 P2+ 优化。

## 6. 现有类清单
`ActionStatus`·`ActionResult`·`ToolImage`·`ToolOutcome`·`ToolContext`·`ToolDefinition`·`ToolError`·`ToolRegistry`·`ToolNameError`·`ToolExecutor`·`ToolRun`·`_StageFailure`·`ToolCallStage`·`ToolResultStage`·`SpillStore`·`SpillRef` + builtin 参数模型（`ReadFileArgs`/`WriteFileArgs`/`ShellArgs`/`TodoWriteArgs`/`UpdateGoalArgs`/`TaskArgs` 等）。

## 7. 候选新增类
无。生产 handler 是函数/闭包，不新增类。

## 8. 需要调整职责的类
- `ToolExecutor` — **KEEP**（流水线顺序是契约，不改）
- `ToolRegistry` — **KEEP**；`ToolDefinition` — **KEEP**；`ToolOutcome` — **KEEP**
- 生产 handler — **ADD（候选）**：注册在 `Runtime.create`（属 app/product 装配，不属本模块职责）

## 9. 函数级规格（核心）

| 函数 | 签名 | 职责 / 业务规则 | 调用者 → 被调用者 | 异常 / 状态 | 测试 | 标记 |
|---|---|---|---|---|---|---|
| `ToolDefinition.schema` | `() -> ToolSchema` | 有 `parameters` 原样透传，否则 pydantic 推导并删根 description | `ToolRegistry.schemas` | — | test_tools | KEEP |
| `ToolRegistry.schemas` | `(only=None) -> list[ToolSchema]` | 导出给模型；`only` 供 Skill 收窄 | `Agent._tool_specs` → — | — | test_agent_loop:416 | KEEP |
| `ToolRegistry.subset` | `(names) -> ToolRegistry` | 取交集，不凭空加名 | profile / Skill | — | test_tools | KEEP |
| `ToolExecutor.run` | `async (call, ctx) -> ToolRun` | 10 步流水线；不存在→TOOL_NOT_FOUND；非法参数→TOOL_INVALID_ARGUMENTS | `run_batch` → pre/policy/ask/execute/post/spill | 错误归一为 outcome 不抛 | test_tools | KEEP |
| `ToolExecutor._pre_execute` | `async (call, definition, ctx, parsed) -> (args, parsed)` | 跑 waterfall；改参后**重新校验**；policy 用改后的值 | `run` → bus.waterfall | 拒绝→_StageFailure | test_stages | KEEP |
| `ToolExecutor._post_execute` | `async (...) -> ToolOutcome` | 跑 waterfall；屏蔽/替换；handler 崩溃按原样返回 | `run` → bus.waterfall | 崩溃不报失败 | test_stages | KEEP |
| `ToolExecutor.run_batch` | `async (calls, ctx) -> list[ToolRun]` | 全部 concurrency_safe 且全部自动放行才并行 | `Agent._run_tools` | fail-closed | test_tools:345/377 | KEEP |
| `ToolExecutor._parallelizable` | `(call) -> bool` | 调 `Policy.check` 判并发安全 | run_batch | — | test_tools | KEEP |
| `ToolExecutor._ask` | `async (...) -> (outcome, decision)|None` | ask 流程；无 approver/超时/异常一律拒绝；授权记忆每 turn 清 | `run` → Approver.approve | deny on failure | test_tools/test_approval_memory | KEEP |
| `ToolExecutor._guard` | `async (awaitable, definition, cancel) -> ToolOutcome` | 执行+超时+取消三通道，第一个到就按它处理 | `run` → handler body | Cancelled 优先 | test_tools:312 | KEEP |
| `ToolExecutor._maybe_spill` | `async (outcome, definition, call, ctx) -> ToolOutcome` | 超长结果落盘回定位符 | `run` → SpillStore.write | 写失败保留原文 | test_spill | KEEP |
| `build_default_tools` | `(execution, *, jobs=None) -> list[ToolDefinition]` | 装配全部内置工具 | `Runtime.create` | — | test_tools | KEEP |

## 10. 数据结构与 Schema
- `ActionStatus` 五态：succeeded / failed / unreachable / timeout / mismatch（五种不同下一步，不是错误分类）
- `ToolOutcome(text, value, action, images, widgets)`：文本给模型、结构化值给 UI
- `ToolContext(session_id, turn, step, cancel, services)`：`require/optional` 取服务
- `ToolRun(outcome, decision, duration_ms, arguments?)`：`arguments` 只在改写过时写

## 11. 对外接口
`ToolDefinition` / `ToolRegistry` / `ToolExecutor` / `ToolOutcome` / `ActionResult` / `stages` 载荷 / builtin 装配函数。

## 12. 依赖关系
依赖 kernel（CancelToken/ErrorCode/EventBus）、llm.types（ToolSchema）、policy、execution；被 agent/runtime（agent.py）、app/product（runtime.py）、app/worlds（caps/tools）使用。禁止 import runtime。

## 13. 调用链
见 `DEPENDENCY_GRAPH.md` §2.4 的 `_run_tools → run_batch → run` 流水线。World 工具走同一执行器（Home/Mobile 的 handler 注册进 registry）。

## 14. 异常处理
- 工具异常归一为 `ToolOutcome`（不崩 loop）；drift 检测同一错误三次提醒
- 参数校验走 pydantic；输出校验失败**不判工具失败**
- post-execute 崩溃不把已发生的副作用报成失败（诱导重试）

## 15. 安全要求
- pre-execute 在权限之前（沙箱改出的路径必须重新判定）
- 路径监狱在 execution；危险等级在 ToolDefinition；判定在 Policy
- 无 approver 的 ask → deny；只读模式只读
- 敏感操作（home_lock_unlock always_confirm / mobile sensitive）独立拦截

## 16. 单元测试
现有充分：test_tools / test_stages / test_spill / test_todo / test_goal / test_subagent。

## 17. 集成测试
`test_mock_world.py:240`（三步真实闭环）、`test_product.py`（审批）、`test_mobile_sensitive.py`(16)、`test_web_fetch_tool.py`。

## 18. 回归测试
- 流水线顺序（pre < policy < body < post < 落盘）不可乱
- 批量并发 fail-closed（全安全才并行）
- 取消优先于超时

## 19. 验收标准
- G6：`Runtime.create()` 后 `bus.listener_count("tools/pre-execute") >= 1`（A5-1）
- 去掉测试假 handler 后，生产 handler 提供等价行为（A5-5）
- 所有既有工具测试全绿

## 20. 尚未确认的问题
- `tools/execute` / `agent/turn-stopping` / `agent/request-error` / `llm/stream` 四个 stage 仍未接（ENGINE_GAP §2.2 标 ❌）——本轮不扩范围
- PTC（工具变 SDK）需 JS 沙箱，未做
- 工具按需发现（全量 schema 成本）属 P2 优化
