# 10 · tool_pipeline.py —— 受控调用管线

> 文件：`agent/tool_pipeline.py`（约 478 行，依赖 `tools.py` + `waterfall.py` + `llm.py`）
> Harness 原型：`packages/core/tools/src/pipeline.ts`（876 行）+ `batch.ts`

## 全文件功能概括

`ToolExecutor`（查表→调函数）外面套的策略外壳。Phase 2 只回答"函数能不能跑"；这条管线回答真正的风险问题：**模型能不能把一句回答变成不可逆的动作**（删文件、花钱、发消息）。

三个保证：

1. **每个工具调用必过三段**：要不要让它跑（审批/guard）→ 跑的时候怎么管（超时/重试）→ 结果怎么说（把关/改写）；
2. **一切决策是"值"不是异常**：allow/deny/ask/block 都是结构化对象，异常只留给编程错误，且崩了也 fail-closed 不炸穿循环；
3. **一切结果收敛为统一的 `ToolResult`**：拒绝、超时、审批被拒都变成 is_error 结果回到 Session——错误也是事实，模型下一 step 看到理由还能自纠。

它兑现了 `tools.py` 当初的承诺："以后加权限/审批/超时，只改一个地方"。

## 重要函数解析

### 决策类型（dataclass）

| 类型 | 种类 | 用途 |
|---|---|---|
| `PreDecision` | allow / deny / ask / cancel | pre-execute 阶段的决定；deny 带 reason + 结构化 code |
| `PostDecision` | accept / block | accept 可改写 content 或 value（二选一）；block 把结果变错误 + feedback 回给模型 |
| `ToolRunContext` | —— | 跨三段共享的**可变**运行时上下文（中间件靠就地修改传信息）；不可变的是 `call` 本身 |

### `ToolPipeline.execute(call)` —— 对外入口

单次调用 = 只有一个元素的批次（`run_batch([call])`）——单调用和批量走同一条代码路径，行为不会分叉（Harness 同款）。

### `run_batch(calls)` —— 批量调度

- `_prepare` 全部调用 → 按模型顺序逐个处理；
- **并行组**：连续的 `_is_parallel()==True` 调用打包进 `ThreadPoolExecutor`（上限 `max_parallel`）；
- **独占调用是屏障**：前后都不许并发插队；
- **执行可以乱序完成，结算永远按模型给出的顺序**（results 数组按索引占位）；
- 结算完 `any(r is None)` 直接炸——调度 bug 宁可炸掉不静默丢结果。

### `_prepare(call)` —— 第一段：要不要让它跑

1. 未知工具 → 直接生成错误结果（不是异常）；
2. `run_waterfall(pre_stages, ...)` → `PreDecision`；策略代码崩了 → fail-closed，当次失败 + `meta["final"]=True`；
3. `ask` → `_resolve_ask` 找审批通道；**通道缺失降级为拒绝**（不是偷偷放行，Harness 原话 "degraded to deny"）；
4. deny/cancel → 错误结果 + 记 deny_code；
5. 放行后 **才** 检查 guards——顺序反了插件就能绕过硬约束（guard 是注册表层红线，不可被插件绕过；guard 崩了也按拒绝处理）。

### `_resolve_ask(ctx, reason)` —— 审批解析

`ApprovalProvider`（Protocol seam，真实实现是人机交互）。四种 outcome：allowed-once → 放行；rejected / cancelled / unavailable → 对应 code 的拒绝。

### `_dispatch` / `_invoke` / `_call_with_timeout` —— 第二段：怎么跑

- `_dispatch`：`run_waterfall(execute_stages, ctx, self._invoke)`——超时/重试/计时插件在这一层包裹；
- `_invoke`：取 `definition.timeout or default_timeout`，交给 `_call_with_timeout` 调 `executor.execute`（executor 原封不动，执行逻辑只有一份）；
- `_call_with_timeout`：**Python 线程杀不死**——超时只返回超时错误结果，被调函数仍在后台跑完（"started bodies drain"）。有副作用的工具必须自己支持取消；
- 外壳自己崩了 → `meta["final"]=True`，post-execute 不再看它。

### `_complete(ctx)` / `_apply_accept` —— 第三段：结果怎么说

- `final` 标记的结果直接返回（管线自身失败，结果不可信，别再加工）；
- post waterfall → `PostDecision`：
  - `block(feedback)` → 结果变成错误 + 纠错反馈回给模型（**模型自纠的入口**）；
  - `accept` 改写：content / value **二选一**（同时给抛契约错误）；**失败的结果不能被改值洗白**——`is_error` 是事实，改了等于审计日志说谎；
- post 阶段异常也收敛成错误结果。

### `_is_parallel(ctx)` —— 并发分类：fail-closed

只认**明确的 True**：未声明 / None / 返回非 True / 分类函数抛异常，一律独占。并发是性能优化，猜错的代价（两个工具并发写同一个文件）远大于串行。

### `stats` —— 观测

calls / denied / asked / blocked / rewritten / timeouts / errors 七个计数，demo 与排障用。

## 文件流程图

```
run_batch(calls)
   │
   ▼
_prepare(call)  ×N ──────────────────────────────────────┐
   │                                                     │
   │  未知工具 ──────────────▶ 错误结果 ──────────────┐   │
   │  pre-execute waterfall（策略插件）                │   │
   │     ├─ deny/cancel ────▶ 错误结果 ─────────────┤   │
   │     ├─ ask → 审批通道                           │   │
   │     │     ├─ 无通道/拒绝/取消 ─▶ 错误结果 ──────┤   │
   │     │     └─ allowed-once ─▶ 继续               │   │
   │     └─ allow                                    │   │
   │           ▼                                     │   │
   │      guards 硬拦（策略之后，不可绕过）            │   │
   │           ├─ 拒绝 ─────────▶ 错误结果 ──────────┤   │
   │           └─ 通过 ──▶ 进入调度                   │   │
   ▼                                                 ▼   │
调度循环（按模型顺序）                                     │
   ├─ 并行安全组（连续声明 safe 的调用）                    │
   │     └─ ThreadPoolExecutor 并发 _dispatch（≤max_parallel）
   └─ 独占调用 = 屏障（等前面全部结束）                     │
        │                                                 │
        ▼                                                 │
_dispatch → execute waterfall（超时/重试/计时插件）         │
        └─ terminal = _invoke → timeout 包装               │
                → executor.execute（末端执行，只有一份实现）│
        │                                                 │
        ▼                                                 │
_complete(ctx) ×N ── post-execute waterfall                │
   ├─ final（管线自身崩了）→ 原样返回                       │
   ├─ block(feedback) ──▶ 错误结果 + 纠错反馈 ─────────────┤
   ├─ accept 改写（失败不可洗白；content/value 二选一）─────┤
   └─ 默认 accept ──▶ 原结果 ──────────────────────────────┤
                                                          │
                                    ▼                     │
              按模型顺序返回 [ToolResult] ◀────────────────┘
                            │
                            ▼
              core.py: append_tool_result 写进 Session
              （拒绝/超时/审批都是事实，模型下 step 可自纠）
```

## 关联模块

| 模块 | 关系 |
|---|---|
| [09-waterfall.md](09-waterfall.md) | 三段各跑一个 waterfall——机制消费者 |
| [02-tools.md](02-tools.md) | `ToolExecutor` 原封不动做末端执行；`ToolDefinition` 新增 `is_concurrency_safe`/`timeout` 给管线看 |
| [06-core.md](06-core.md) | `Agent.pipeline`：同 step 的多个 tool_call 交给 `run_batch`；日志先记全部 tool/call 再按模型顺序记 tool/result |
| `tests/test_tool_pipeline.py` | 各阶段决策、调度、洗白禁令的可执行规格 |
