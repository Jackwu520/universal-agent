# P1 任务：Agent Core 可靠性

> 优先级 P1 · 目标：完成判定、Token 预算、LLM/Turn 超时、Memory 更新与遗忘、stage 生产接线。
> **本阶段不含任何 Control Plane 功能、不含跨 World 编排、不含 Mobile Runtime。**

---

## P1-01 · 完成判定策略可插拔（G8）

- **目标**：把"turn 是否结束"从纯模型自报（无 tool_calls → COMPLETED）升级为可插拔策略，与 goal/todo 投影联动，防止提前宣布完成或无限打磨。
- **依赖任务**：P0-01（本轮设计已完成）。
- **涉及模块**：`agent/runtime`（agent.py, events.py）、`agent/tools`（stages 模式参照）、`core/session`（projection/goal 只读）。
- **涉及文件**：`src/universal_agent/agent/runtime/agent.py`（`_drive:514`）、`events.py`（`StepGate` 旁新增 `TurnStopGate` 候选）、`app/product/runtime.py`（装配 stage handler）。
- **涉及类**：`Agent`（MODIFY）、新增候选 `TurnStoppingPolicy(Protocol)`（不新增 Planner 类）。
- **涉及函数**：`Agent._drive`（MODIFY：每步后调 `bus.waterfall("agent/turn-stopping", gate)`）；`Agent._goal_note`（KEEP，只读状态不读原文）。
- **需要新增的接口**：候选 `agent/turn-stopping` stage + `TurnStopGate(step, tools_called, goal_state, todo_state, decision)` 载荷。
- **允许的架构变化**：在既有 stage 机制上加一个 handler；loop 主体 while 不替换。
- **不允许修改的范围**：不改 `max_steps` 硬上限语义（作为最后防线）；不改模型规划主体地位；不改 SessionLog 事实层；不 import app。
- **测试计划**：新增 `tests/test_turn_stopping.py`（goal 未完成策略阻止 COMPLETED、无 handler 时退回旧行为、策略异常 fail-open 不卡死）；保留 `test_agent_loop.py:121` 既有断言。
- **验收标准**：零 handler 时行为与现状逐字一致（回归）；有 handler 时 A8-3（goal 未完成策略能阻止 COMPLETED）通过；`max_steps` 仍生效。
- **回滚方案**：删除 stage 调用点与 handler 注册，恢复 `_drive` 的 `if not calls: COMPLETED` 单行判定；无需数据迁移。

---

## P1-02 · 事前 token 估算 + 溢出重试测试（G7）

- **目标**：压缩从"等 400 再压"改为"发请求前就知道要压"；补"400 → force 压缩 → 重发"集成测试。
- **依赖任务**：P0-01。
- **涉及模块**：`core/llm`（meter.py）、`agent/runtime`（agent.py `_messages`/`_maybe_compact`）。
- **涉及文件**：`core/llm/meter.py`、`agent/runtime/agent.py`、`tests/test_llm_meter.py`（补测）、新增 `tests/test_context_overflow.py`。
- **涉及类**：`TokenMeter`（MODIFY：加 `estimate()`）、`Agent`（MODIFY：`_messages` 后估算）。
- **涉及函数**：`TokenMeter.estimate(messages, tools) -> int`（ADD，字符启发 + usage 锚点校正）；`Agent._drive`（MODIFY：估算超预算先 `_maybe_compact(force=True)` 再发）；保留 `ErrorCode.CONTEXT_OVERFLOW` 分支作为兜底。
- **需要新增的接口**：无对外新接口（内部方法）。
- **允许的架构变化**：在 `TokenMeter` 加方法；不动 `ContextBuilder.build` 纯函数语义。
- **不允许修改的范围**：不改 7 种 chunk 折叠契约；不放宽 `test_context_budget.py` 断言；不引入新依赖。
- **测试计划**：A6-1（构造超预算历史，断言发请求前压缩、无 CONTEXT_OVERFLOW）、A6-2（强制 400 → force 压缩 → 重发成功）。
- **验收标准**：长历史不再多付一次注定失败的请求；估算偏保守（宁可多压不可溢出）；既有 15 项预算测试全绿。
- **回滚方案**：移除 `estimate()` 调用点，恢复仅靠 400 触发；`TokenMeter` 保留 `record` 原样。

---

## P1-03 · turn / LLM 请求级超时（G10）

- **目标**：给一次 LLM 流与整个 turn 加硬超时，超时写 `turn/end{error}` 并释放 resident 槽位。
- **依赖任务**：P1-02（复用估算后的预算上下文）。
- **涉及模块**：`core/llm`（retry.py）、`agent/runtime`（agent.py, config）、`app/product`（api.py residents 释放）。
- **涉及文件**：`core/llm/retry.py`（`RetryPolicy` 加 `request_timeout_s`）、`agent/runtime/agent.py`（AgentConfig 加 `turn_timeout_s`）、`app/product/api.py`（异常路径释放 resident）。
- **涉及类**：`RetryPolicy`（MODIFY）、`AgentConfig`（MODIFY）。
- **涉及函数**：`stream_with_retry`（MODIFY：包超时，卡住时取消流）；`Agent._drive`（MODIFY：turn 总时限检查）；`Agent._run_turn`（MODIFY：超时写 `turn/end{error}`）。
- **需要新增的接口**：`AgentConfig.turn_timeout_s: float|None`、`RetryPolicy.request_timeout_s: float|None`（均为配置字段）。
- **允许的架构变化**：配置字段扩展；不改变取消令牌语义（Cancelled 仍是 BaseException，优先级最高）。
- **不允许修改的范围**：不改 `CancelToken`；不把超时做成杀进程；不改工具级超时（`ToolExecutor._guard`）。
- **测试计划**：A6-3（假 adapter 卡住→时限内收尾写 turn/end{error}）、A6-4（多步任务超总时限→BLOCKED/ERROR，resident 释放）、A6-5（超时与取消同时发生→按取消处理）。
- **验收标准**：卡住的会话不再永久占 resident 槽位；三条 A6 测试全绿；取消仍优先。
- **回滚方案**：移除超时字段与检查，`RetryPolicy`/`AgentConfig` 保留原字段默认 None（行为退化为当前）。

---

## P1-04 · 记忆更新与遗忘（G5）

- **目标**：`MemoryStore` 加 `update`/`forget`，暴露 `memory_update`/`memory_forget` 工具，事件化保证跨会话一致。
- **依赖任务**：P0-01。
- **涉及模块**：`agent/memory`（store.py）、`agent/runtime`（prompt.py 提醒）、`app/product`（runtime.py 装配）。
- **涉及文件**：`agent/memory/store.py`、`app/product/runtime.py`、`tests/test_extensions.py`（补测）。
- **涉及类**：`MemoryStore`（MODIFY）、`MemoryRecord`（MODIFY 候选加 `updated_at`/`tombstone`）。
- **涉及函数**：`MemoryStore.update(id, text, tags)`（ADD）、`MemoryStore.forget(id)`（ADD）、`build_memory_tools`（MODIFY：加两个工具定义，危险等级 WRITE）；prompt 提醒"用户纠正用 update 不要重复 write"（文案改动）。
- **需要新增的接口**：`memory_update` / `memory_forget` 工具（name + pydantic Args + danger=WRITE）。
- **允许的架构变化**：JSONL 追加"更新/遗忘"记录（不改历史）；Memory 仍不碰 Session。
- **不允许修改的范围**：不改 `MemorySource.contribute` 的 recent(4)/max_chars=2000 语义；不做语义检索（P2）；不改 SessionLog。
- **测试计划**：A4-1（write→update→重启→search 只返回新版）、A4-2（forget→重启不进 system）、A4-3（事件化一致）、A4-4（更新不存在 id→明确错误不新建）。
- **验收标准**：四条 A4 全绿；记错事实可被纠正；既有 memory 测试不回退。
- **回滚方案**：移除两个工具与 store 方法；历史中追加的更新/遗忘记录可被忽略（向前兼容：旧代码读不认识的记录类型时跳过——需在 `_load` 防御）。

---

## P1-05 · 生产 stage handler 接线（G6）

- **目标**：把路径监狱/danger 判定挂到 `tools/pre-execute`，审计挂 `tools/post-execute`，预算提醒挂 `agent/pre-step`，证明插口在生产生效。
- **依赖任务**：P0-01。
- **涉及模块**：`app/product`（runtime.py 装配）、`agent/tools`（executor.py 流水线保持）、`agent/runtime`（agent.py `_enter_step` 保持）、`core/execution`（Workspace 判定）。
- **涉及文件**：`app/product/runtime.py`（`create` 里 `bus.on(...)`）、`tests/test_stages.py`（加生产断言）。
- **涉及类**：无新类；`Runtime`（MODIFY：装配 handler）。
- **涉及函数**：`Runtime.create`（MODIFY：注册 ≥1 个 handler）；handler 为闭包/函数（ADD）。
- **需要新增的接口**：无新公共接口（只注册既有 stage）。
- **允许的架构变化**：在装配层注册 handler；handler 只读/改写参数，不改流水线顺序。
- **不允许修改的范围**：不改 `ToolExecutor.run` 的 10 步顺序；不改 `Policy.check`；handler 崩溃不得把副作用报失败。
- **测试计划**：A5-1（listener_count ≥ 1）、A5-2（生产 handler 改写 path→policy 判改写后的值）、A5-3（post-execute 审计事件可查）、A5-4（pre-step 拒绝）、A5-5（注释掉测试假 handler，生产行为不变）。
- **验收标准**：五条 A5 全绿；`grep -rn '\.on("tools/'` 有生产命中（非仅测试）。
- **回滚方案**：删除 `Runtime.create` 中的 `bus.on(...)` 注册；handler 代码保留但未注册即无行为——回滚零风险。
