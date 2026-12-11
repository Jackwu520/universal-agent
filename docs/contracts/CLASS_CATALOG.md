# 核心类目录（Agent 聚焦版）

> 源码快照 2026-12-11。`src/universal_agent/` 下 **124 个 Python 文件 / 326 个类**。
> 本文件只深讲**决定 Agent 运行形状的 24 个类**；全量 326 类的 AST 表格见同目录
> [`02_CLASS_CATALOG.md`](02_CLASS_CATALOG.md)，两者互补，不重复。
>
> 标记：`[代码]` 直接读源码确认 · `[测试]` 有测试证明 · `[推断]` 静态调用关系推断 ·
> `UNKNOWN` 无法从当前快照确认。行号是本快照行号，检索以「文件 + 类名」为主键。

---

## 0. 先记住三件事

1. **Agent 里没有 Planner 类。** 意图理解 / 推理 / 规划 / 工具选择由 LLM 完成，
   `PromptBuilder` + `ToolDefinition.schema()` 决定它看到什么。
2. **只有一个事实写入口**：`SessionLog.append()`。其他类要么写事件，要么读事件。
3. **两类"运行时"别混**：`Core/Session` 的事件是**事实**（落盘），
   `TypedEventBus` 的事件是**广播**（可丢，给 UI）。

---

## 1. 中心节点：`Agent`

- **位置**：`agent/runtime/agent.py:163`（`[部分方法工作区未提交]`，见 §10）
- **为什么存在**：把"折上下文 → 调模型 → 跑工具 → 落事实"固定成不可绕过的循环；
  四条不变量（先落盘再执行 / assistant 必落盘 / turn/end 必写 / 取消是 BaseException）在此守住。
- **重要属性**（`agent.py:175-208`）：
  `_log`（事实）、`_llm`、`_executor`、`_prompt`、`_context`、`_bus`、`_selection`、
  `_sources`、`_services`、`_goal`、`_inbox`、`_steps`、`_admitted_system`、`_drift`、
  `_step_notes`、`_compactor`、`_running`、`_cancel_used`、`_context_injected`。
- **重要方法**：`run_turn():312`、`_run_turn():331`、`_drive():514`、`_maybe_compact():401`、
  `_enter_step():475`、`_messages():832`、`_admit_system():878`、`_tool_specs():500`、
  `_run_tools():700`、`_raise_drift():782`、`inject():251`、`rebind():264`、`status():239`。
- **继承 / 协议**：无。
- **创建的对象**：`ContextBuilder`（未注入时）、`Compactor`、`SessionGoalService`、
  `SteeringInbox`、`DriftDetector`、`TypedEventBus`（未传时）。
- **依赖对象**：`SessionLog` / `LlmRegistry` / `ToolExecutor` / `PromptBuilder` /
  `ContextBuilder` / `Compactor` / `TypedEventBus` / `SteeringInbox` / `DriftDetector`。
- **使用者**：`Runtime.build_agent/agent()`（`app/product/runtime.py`）、`api.py`、CLI。
- **流程位置**：中心。所有能力围绕它转；它本身不 import `app.*`。

### 类关系（谁把什么交给它）

```
Runtime ──构造──> Agent ──持有──> SessionLog / LlmRegistry / ToolExecutor
                    │
                    ├─ 每步调 ──> ContextBuilder.build()  （纯函数）
                    ├─ 每 turn 调 ─> Compactor.plan/summarize()
                    ├─ 每步调 ──> TypedEventBus.waterfall("agent/pre-step")
                    └─ 有工具时 ─> ToolExecutor.run_batch()
```

---

## 2. 事实层：写入与重放

### 2.1 `SessionLog` — 唯一事实写入口

- **位置**：`core/session/log.py:62`
- **为什么存在**：内存里没有 `messages` 列表；所有事实 append-only 落盘，模型每次从日志折叠上下文。
  这样崩溃恢复、导出、事后审计看到的是同一份东西。
- **重要属性**：`_store`（`JsonlStore`）、`_events`、`_clock`、`meta`、`session_id`。
- **重要方法**：`create():81` / `load():106`（工厂）、`append():134`（唯一写入口）、
  `flush():155`、`user_message():187`、`system_message():160`、`assistant_message():191`、
  `tool_result():206`、`turn_start():228` / `turn_end():232`、`step_start():245` / `step_end():250`。
- **依赖**：`JsonlStore`、`SessionEventType` / 各 `*Data` 模型（`core/session/events.py`）。
- **使用者**：`Agent`、`api.py`、`export.py`、`session/goal.py`、`session/repair.py`。
- **流程位置**：每一步的输入输出都过它；`_run_tools` 先写 `tool/call` + `tool/start` 再执行。

### 2.2 `JsonlStore` — 会话持久化

- **位置**：`core/session/store.py:77`
- **为什么存在**：把事件序列写成 JSONL；索引是派生的，删掉也能从文件重建。
- **重要方法**：`append()` / `load()` / `list_meta()` 等（详见 02 的附录表）。
- **被谁创建**：`Runtime.create()`（`app/product/runtime.py`）创建一次，传给所有 `SessionLog`。
- **流程位置**：`SessionLog.flush(durable=True)` 时落盘，不是每条事件立即 fsync。

### 2.3 `SurfaceReplace` / `fold_surface_nodes` — 遮蔽与重放

- **位置**：`core/session/events.py`（`SurfaceReplace`）、`core/session/surface.py:42`（折叠函数）
- **为什么存在**：压缩和裁剪**不删日志**，只追加一条"把 [start,end] 遮掉"的事件。
  原文仍在，可换预算重放。
- **关键规则**（`surface.py:52-84`）：system 单例、固定队首、**不看 shadowed**；
  代替者输出在**区间起点**而不是自身 seq。
- **使用者**：`Agent._messages()`、`core/session/projection.py`、`tests/test_compaction.py`。

### 2.4 `ProjectionRegistry` — 派生视图

- **位置**：`core/session/projection.py:27`
- **为什么存在**：UI 与 API 需要的标题、状态、用量、todo 等都可从事件重算，
  不需要第二份可变状态。`default_registry()` 注册 10 个 key（第 54-67 行）。
- **使用者**：`api.py`（会话列表、状态角标）、`Agent._todos_snapshot()`。
- **与中台的关系**：这是未来 Control Plane 读 Agent 状态的**正确入口**（只读，不写入）。

---

## 3. 上下文与推理支撑

### 3.1 `ContextBuilder` / `BuiltContext`

- **位置**：`agent/runtime/context.py:139` / `:119`
- **为什么存在**：把日志节点裁成一次请求放得下的消息列表，同时报告"丢了哪些 seq"。
- **关键设计**：`build(nodes)` 是**纯函数**——不再往 system 补话、不再悄悄 pop，
  所以重放同一日志必得同一请求（`context.py:120-127` 的 docstring 明确写了这条理由）。
- **重要方法**：`build():148`、`group_node_units():52`、`estimate_chars():106`、
  `keep_last_images():80`。
- **依赖**：`core/llm/types.py` 的 `Message` 家族；不依赖 `Agent`。
- **使用者**：`Agent._messages()`。
- **测试**：`tests/test_runtime_extras.py`、`tests/test_compaction.py`。

### 3.2 `Compactor` / `CompactionPlan`

- **位置**：`agent/runtime/compact.py:112` / `:69`
- **为什么存在**：跨 turn 累积撑爆上下文时，把最早一段用 LLM 摘要替代，写 `compaction` 事件。
- **关键约束**：`plan():134` 过滤 system（否则 `start>end` 损坏日志）；
  `summarize():206` 失败就抛错、调用方放弃压缩；两处都按"消息组"切边界。
- **使用者**：`Agent._maybe_compact():401`，`force=True` 用于上游 400。

### 3.3 `PromptBuilder` / `ContextSource` / `AgentsMdSource`

- **位置**：`agent/runtime/prompt.py:101` / `:53`、`agents_md.py:39`
- **为什么存在**：prompt 分节、确定性；`ContextSource` 是技能/记忆/项目约定的统一扩展点。
- **关键方法**：`PromptBuilder.build(ctx):103`（固定顺序：身份→规则→一次性提醒→来源）、
  `ContextSource.observe()/contribute()/filter_tools()`、`AgentsMdSource.contribute()`（每轮重读）。
- **实现者**：`SkillSource`（`extensions/skill.py:214`）、`MemorySource`（`memory/store.py:103`）、
  `AgentsMdSource`、`StaticSource`（product/profiles.py）。
- **依赖方向**：extensions / memory **允许**依赖 `runtime.prompt`，但 runtime 不反向依赖它们
  （`tests/test_layering.py:63-64` 注明）。

### 3.4 `DriftDetector`

- **位置**：`agent/runtime/drift.py:51`
- **为什么存在**：检测"同一错误重发三次"和"计划六步没推进"，只给一句提示，不自动纠正。
- **重要方法**：`record_call():66`、`record_plan():78`、`after_step():87`。
- **使用者**：`Agent._run_tools():700`（整批后 `record_plan`）与 `_raise_drift():782`。
- **关键**：提示放 `step_notes` 进下一步 system，**不落盘**（`drift.py:14-15` 解释原因）。

---

## 4. 输入与生命周期

### 4.1 `SteeringInbox` / `InboxItem`

- **位置**：`agent/runtime/inbox.py:37` / `:29`
- **为什么存在**：区分 `next-turn`（等本轮结束）与 `next-step`（下一步边界插入），
  两类时机不同，用两条 deque 而不是一个布尔开关（`inbox.py:7-11`）。
- **重要方法**：`push():42`、`claim_turn():51`、`claim_step():54`、`return_items():57`。
- **使用者**：`Agent.send/steer/inject`、HTTP `/steer`、`/inject`。
- **状态**：**内存队列、无 payload、不落盘**。外部事件进来会丢——这是当前最大的事实层缺口。
- **工作区新增**：`inject()`（`agent.py:251`）入 next-step 但不唤醒；
  API `/inject`（`api.py:621`）调它。

### 4.2 `AgentStatus` / `rebind`

- **位置**：`agent.py:141` / `:264`（`[工作区未提交]`）
- **为什么存在**：常驻 Agent 后，`bus`（SSE 通道）、`executor`（权限/审批）、`config`
  属于"这一轮"，log / inbox / 已入院 system 属于"这个会话"。`rebind()` 只换前者。
- **关键守卫**：`_running` 为真时拒绝 rebind（`agent.py:281`），否则同一次工具调用会看到两套策略。
- **使用者**：`api.py::_resident():386`（`rebind=True` 走请求，`rebind=False` 走 inject）。

### 4.3 `CancelToken`

- **位置**：`core/kernel/cancel.py:47`
- **为什么存在**：统一取消信号，含父子级联（父取消子代理）。
- **关键**：`Cancelled` 是 `BaseException`，不会被 `except Exception` 吞掉。
- **工作区新增**：`Agent.run_turn():312` 处理"一次性令牌"——已用过的令牌在新 turn 换新，
  避免"取消过一次，这个会话从此跑不动"。

---

## 5. 工具链

### 5.1 `ToolDefinition` / `ToolOutcome` / `ActionResult`

- **位置**：`agent/tools/types.py:156` / `:91` / `:52`
- **为什么存在**：`ToolDefinition` 把 name + 描述 + 参数模型 + 危险等级绑定，
  注册时无法只注册一部分（`types.py:4-9`）；`ToolOutcome` 把"给模型看的文本"与
  "给 UI 的结构化值"分开。
- **重要字段**：`args_model`、`danger`、`concurrency_safe`、`timeout_s`、`output_model`、
  `world`、`target_type`、`always_confirm`、`spillable`。
- **重要方法**：`ToolDefinition.schema():188`（有 `parameters` 就原样透传，否则由 pydantic 推导并删根 description）。
- **结果契约**：`ActionResult.status` 五态（succeeded/failed/unreachable/timeout/mismatch），
  是 World 层"验证执行结果"的回传通道。

### 5.2 `ToolRegistry`

- **位置**：`agent/tools/registry.py:35`
- **为什么存在**：唯一的能力注册表，`schema()` 决定模型能看到哪些工具。
- **重要方法**：`register/extend/subset/schemas/names`。
- **使用者**：`Agent._tool_specs():500`（`sources.filter_tools()` 只做收窄）、
  `ToolExecutor`、`Runtime`。

### 5.3 `ToolExecutor` / `ToolRun`

- **位置**：`agent/tools/executor.py:80` / `:43`
- **为什么存在**：唯一判定权限的地方；工具实现里不允许 `if dangerous: ask_user()`。
- **重要方法**：`run():131`、`_pre_execute():199`、`_post_execute():264`、
  `run_batch():303`、`_ask():?`、`_execute():468`、`_finish():521`。
- **流水线**（`executor.py:131-190`）：参数校验 → `waterfall("tools/pre-execute")` →
  `Policy.check()` → approval → `_execute` → 输出校验 → `waterfall("tools/post-execute")` → spill。
- **关键**：pre-execute 在权限**之前**（沙箱改出的路径必须重新判定）；
  post-execute 在落盘**之前**且崩溃不把已发生的副作用报成失败。
- **依赖**：`ToolRegistry`、`Policy`、`TypedEventBus`、`SpillStore`。

### 5.4 `ToolCallStage` / `ToolResultStage`

- **位置**：`agent/tools/stages.py:33` / `:48`
- **为什么存在**：`waterfall` 的载荷类型。`ToolCallStage.arguments` 是"作数的参数"，
  与 `call.arguments`（模型原话）分开；改写过的参数会由 `ToolRun.arguments` 落进
  `tool/result`，重放时才知道实际跑了什么。
- **使用者**：扩展 / 沙箱 handler；当前**没有生产 handler 注册**（只有测试）。

---

## 6. 事件与策略

### 6.1 `TypedEventBus`

- **位置**：`core/kernel/events.py:38`
- **为什么存在**：三档派发——`emit` 隔离异常（UI 广播）、`serial` 不隔离（当前零生产调用）、
  `waterfall` 决策链（可改值/拒绝）。
- **重要方法**：`on():52`、`emit():86`、`serial():93`、`waterfall():97`。
- **已接的 waterfall**：`tools/pre-execute`、`tools/post-execute`、`agent/pre-step`。

### 6.2 `Policy` / `Decision` / `ApprovalRequest`

- **位置**：`core/policy/permission.py:108` / `:51` / `:88`
- **为什么存在**：allow / deny / ask 三态闭集，`ask` 无 approver 时 fail-closed。
- **重要方法**：`Policy.check(name, arguments, danger) -> Decision`。
- **使用者**：`ToolExecutor.run():131` 与 `_parallelizable()`（批量并发判定）。
- **关键**：判定出口唯一，未来中台下发策略只需换 `Policy` 来源，不改判定逻辑。

---

## 7. LLM 与执行

### 7.1 `LlmRegistry` / `CallSpec`

- **位置**：`core/llm/registry.py:37` / `:30`
- **为什么存在**：一个通用 OpenAI 兼容适配器服务多家 provider；`CallSpec` 冻结这一次调用的配置代。
- **重要方法**：`prepare():81`、`build_request():91`、`adapter_for():73`。
- **使用者**：`Agent._drive()`、`Compactor.summarize()`、`Runtime.create()`。
- **相关**：`core/llm/fold.py::fold_chunks` 把 7 种 StreamChunk 折成消息；
  `retry.py::stream_with_retry` 把重试包在流外面并落 `llm/retry` 事件。

### 7.2 `Workspace` / `LocalExecution` / `ExecRegistry`

- **位置**：`core/execution/local.py:34` / `:86`、`handles.py:292`
- **为什么存在**：路径监狱 + 可取消子进程 + 输出上限；所有本地副作用的唯一出口。
- **使用者**：`build_default_tools()` 造出的文件/shell 工具；`Runtime` 持有 `ExecRegistry`
  以便会话结束整批收掉后台任务。
- **注意**：这是"Computer World"的实际承载者（`app/worlds/computer/` 只有 `__init__.py`）。

---

## 8. 装配层

### 8.1 `Runtime` / `WorldGroup`

- **位置**：`app/product/runtime.py:129` / `:103`
- **为什么存在**：唯一知道所有层的地方；CLI / HTTP / Desktop 只跟它打交道。
- **重要方法**：`create():181`（装配一切）、`agent()/build_agent():792/807`、
  `set_world_enabled():726`、`close():?`。
- **重要属性**：`tools`、`skills`、`memory`、`execution`、`home_store`、`worlds`、
  `residents`（工作区新增，`api.py:248`）。
- **流程位置**：启动一次，造出 Agent；**不是**控制中台，只是本机宿主。

---

## 9. 类之间的关系总表

| 关系类型 | 例子 | 证据 |
|---|---|---|
| 继承 | `AgentsMdSource` / `SkillSource` / `MemorySource` → `ContextSource` | 各文件类声明 |
| 数据契约 | `ToolOutcome` / `TurnResult` → `StrictModel` | 保证 JSONL 可序列化 |
| 协议实现 | `MqttHomeStore` / `HaHomeStore` → `HomeStore`（Protocol，非继承） | `home/caps.py:44` |
| 组合 | `Agent` 持有 `SessionLog` + `ToolExecutor` + `ContextBuilder` | `agent.py:175-208` |
| 工厂 | `Runtime.create()` 造 `ToolRegistry` / `JsonlStore` / `WorldGroup` | `runtime.py:181-490` |
| 动态注册 | `ToolRegistry.extend(build_home_tools(...))` | `runtime.py:213+` |
| 事件回调 | `TypedEventBus.on/emit/waterfall` | `core/kernel/events.py` |

---

## 10. 工作区未提交内容（相对 HEAD）

以下类/方法在**当前工作区**存在但不在 HEAD，本报告按工作区源码分析（标注 `[工作区未提交]`）：

- `AgentStatus`（`agent.py:141`）、`Agent.status():239` / `inject():251` / `rebind():264` /
  `_run_turn():331`、`_running` / `_cancel_used` / `_context_injected`。
- `api.py` 的 `residents`（`:248`）、`_resident():386`、`_evict_residents():432`、
  `/inject`（`:621`）、`/status` 的 resident 字段（`:577`）。
- `app/product/runtime.py` 对应改动；`tests/test_inbound.py`（7 个用例）。

**这些不是"未来计划"，是当前代码事实。** 详见 `AGENT_EXECUTION_FLOW.md` §4。
