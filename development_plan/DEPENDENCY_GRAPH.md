# 依赖关系图（源码核实）

> 快照 2026-12-11。**必须区分四种关系**，不得把 import 当作完整调用链：
> ① `import` 静态引用 · ② 实例化 / 依赖注入（DI） · ③ 动态注册 · ④ 真实运行时调用。
> 证据：`src/universal_agent/` 全量 AST + `tests/test_layering.py` + `docs/code_knowledge/DEPENDENCY_GRAPH.md`。

---

## 1. 组的依赖方向（顶层）

由 `test_layering.py` 机器强制。**箭头 = "可以 import"**（上依赖下，反向禁止）：

```
        app/  (product 装配层 · 唯一知道产品)
          │   worlds / visual / product
          ▼
        agent/ (tools · memory · extensions · runtime)
          │
          ▼
        core/  (kernel · llm · policy · session · execution · observability)
```

- `product` 可 import 全部 13 层；`kernel` 只能 import 自己。
- `worlds` / `visual` 是兄弟，只向下依赖 tools/kernel/llm/policy/execution，**互不知 runtime/session/product**。
- World 之间禁止互相 import（`test_worlds_do_not_import_each_other`）。

---

## 2. 四类关系：逐条区分

### 2.1 静态 import 关系（层内/向下，非调用链）

| 源文件 | import 的关键对象 | 用途 |
|---|---|---|
| `agent/runtime/agent.py` | `SessionLog` / `LlmRegistry` / `ToolExecutor` / `PromptBuilder` / `ContextBuilder` / `Compactor` / `TypedEventBus` / `SteeringInbox` / `DriftDetector` / `CancelToken` | 类型标注 + 构造 |
| `agent/tools/executor.py` | `ToolRegistry` / `Policy` / `Approver` / `TypedEventBus` / `SpillStore` | 参数类型 + 调用 |
| `agent/tools/builtin/files.py` `shell.py` | `LocalExecution` / `Workspace` / `ExecHandle` / `ExecRegistry` | 副作用经 execution 出口 |
| `agent/extensions/skill.py` `memory/store.py` | `runtime.prompt.ContextSource` | **协议实现**（唯一允许 runtime 反向被依赖的理由） |
| `app/worlds/*/caps.py` `tools.py` | `ToolDefinition` / `ToolOutcome` / `ActionStatus` / kernel `CancelToken` | 工具定义与结果契约 |
| `app/product/runtime.py` | 几乎全部层 | 装配（唯一知道所有层的文件） |
| `core/session/*` | `core/llm.types`（Message 家族）、`core/kernel`（Clock/ids/errors） | 事实层数据契约 |

**只读 import**：`core/session/events.py` 定义事件闭集，`session/log.py` import 它们，但**不 import runtime**。

### 2.2 实例化 / 依赖注入（真实构造关系）

| 构造者 | 被构造 / 注入的对象 | 注入时机 |
|---|---|---|
| `Runtime.create`（runtime.py:181） | `LlmRegistry.from_env` → `Workspace` → `LocalExecution` → `SpillStore` → `MemoryStore` → `ToolRegistry` → `build_default_tools` → 各 World store 与工具 → Connector / MCP → Skill / Attachment → `TypedEventBus` → 读 `.ua/worlds.json` | 进程启动一次 |
| `Runtime.agent` / `_turn_deps`（runtime.py:807/865） | 每轮 `ToolExecutor`（传**同一个 bus**）、`sources=[AgentsMdSource, SkillSource, MemorySource, ...]`、`AgentConfig`、`services` 袋 | 每条消息一次 |
| `Runtime.rebind_agent`（runtime.py:958） | 常驻 Agent 换 `executor` / `bus` / `config` / `services`；**不换** log / inbox / 已入院 system | 两个 turn 之间 |
| `Agent.__init`（agent.py:164） | 未注入时自造 `ContextBuilder` / `Compactor` / `SessionGoalService` / `SteeringInbox` / `DriftDetector` / `TypedEventBus` | Agent 构造时 |
| `JsonlStore`（Runtime.create 创建一次） | 传给所有 `SessionLog` | 启动一次 |
| World seam（MusicSeam / NewsSeam / WebSeam） | `register(provider)` 注入具体 provider（fake / kugou / rss / http） | 装配期 |
| `ToolExecutor.__init`（executor.py:81） | `registry` / `policy` / `approver` / `bus` / `spill` 由 Runtime 注入 | 每轮 |

**关键约束**：`Agent._admitted_system = log.last_system_text()`（续接不白写 system）；`_context_injected = context is not None`（rebind 不许覆盖显式装配）。

### 2.3 动态注册关系（运行期改变可见能力）

| 注册点 | 注册内容 | 生效方式 |
|---|---|---|
| `ToolRegistry.extend`（registry.py:50） | `build_home_tools` / `build_mobile_tools` / `build_music_tools` / `build_news_tools` / `build_web_tools` / `build_visual_tools` / MCP / Connector / Skill 的工具集 | 决定 `schemas()` → 模型可见工具 |
| `TypedEventBus.on`（events.py:52） | `emit` 监听者：SSE 推流（api.py）、CLI 渲染（cli.py）、UI 事件 | 广播，可丢 |
| `TypedEventBus.waterfall`（events.py:97） | `tools/pre-execute` / `tools/post-execute` / `agent/pre-step` handler | **生产注册点 0**（仅测试注册）→ G6 |
| `ProjectionRegistry.register`（projection.py:32） | 10 个只读投影 key（title/status/usage/todo/goal...） | `/sessions` 列表、UI 角标 |
| `ContextSource.filter_tools`（prompt.py:70） | Skill / Memory / AgentsMd 对工具集取交集 | 只允许收窄，不许凭空加名 |
| `WorldGroup` / `set_world_enabled`（runtime.py:103/726） | 按名字整体开关工具组 | **只影响模型可见性，不碰后台连接** |

### 2.4 真实运行时调用链（一次请求，源码逐行核实）

```
[入口] api.py::send_message / stream  (或 cli.py::main / desktop.py)
   │  取会话锁 → _resident(rt, session_id, rebind=True)   [api.py:386]
   │  commands.parse() → agent.send() → SteeringInbox.push(NEXT_TURN)
   ▼
Agent.run_turn()                       [agent.py:312]
   │  claim_turn → 一次性 cancel 令牌处理 → _running=True
   ▼
Agent._run_turn(items)                 [agent.py:331]
   │  逐条 log.user_message() → 重置 steps/drift → turn=last_turn()+1
   │  executor.begin_turn(turn) → log.turn_start + flush(durable)
   │  bus.emit(EVENT_TURN_START) → sources.observe() → llm.prepare()
   │  _maybe_compact(spec, turn)                     [agent.py:401]
   ▼
Agent._drive(turn, spec, texts)        [agent.py:514]   ← while steps < max_steps
   │  ① _enter_step() → bus.waterfall("agent/pre-step") → StepGate [拒绝则 BLOCKED, steps=0]
   │  ② log.step_start() + bus.emit("agent/step-start")
   │  ③ claim_step() 插话落盘
   │  ④ _messages(spec): _admit_system → fold_surface_nodes → ContextBuilder.build
   │                      → 有裁剪则 log.context_trimmed + 重新折 [agent.py:832]
   │  ⑤ llm.build_request → stream_with_retry → 每 chunk bus.emit("agent/chunk")
   │  ⑥ fold_chunks → log.assistant_message → bus.emit("agent/assistant")
   │  ⑦ 无 tool_calls → COMPLETED；有 → _run_tools() → 下一循环
   │     溢出：ErrorCode.CONTEXT_OVERFLOW 且未降级 → _maybe_compact(force=True) + continue
   ▼
Agent._run_tools(calls, turn, step)    [agent.py:700]
   │  先 log.tool_call + log.tool_start + flush(durable=True)
   │  → ToolExecutor.run_batch()        [executor.py:303]
   │       └ run(call, ctx)             [executor.py:131] 流水线：
   │          参数校验 → _pre_execute(waterfall) → Policy.check → _ask(approver)
   │          → _execute(_guard: 超时/取消/副作用) → _validate_output
   │          → _post_execute(waterfall) → _maybe_spill → _finish(ToolRun)
   │  → 每条 log.tool_result() → _persist_state_change(todo) → drift.record_call
   │  → bus.emit("agent/tool-finish") → 整批后 drift.record_plan + _raise_drift
   ▼
Agent._run_turn 收尾：log.turn_end(reason) + flush(durable) + bus.emit(EVENT_TURN_END)
   ▼
[出口] TurnResult → send_message 返回 dict；stream 从 chunk/assistant/turn-end 推 SSE
```

**World 内部调用**（以 Mobile tap 为例，说明"验证独立"）：
```
build_mobile_tools 的 tool handler (caps.py:1505)
   → store.observe() 前置快照 → sensitive.assess_action() 敏感拦截
   → verify.hit_test 找目标 → store.tap(x,y) → store.observe() 后置快照
   → verify.verify_tap(before, after, x, y) → Verdict
   → _action_outcome() → ToolOutcome{status(五态), value(ActionSnapshot), images}
```
Home 同理：`caps.py::act` 执行前后校验状态，区分 MISMATCH / UNREACHABLE / 已达成。

---

## 3. 关键节点的调用者 / 被调用者

| 节点 | 真实调用者（谁调用它） | 被调用者（它调用谁） |
|---|---|---|
| `Agent.run_turn` | `api.py::send_message/stream`、`cli.py::_single_turn`、`Runtime._run_child`（子代理）、`run_until_idle` | `_run_turn` |
| `Agent._drive` | `_run_turn` | `_enter_step` / `_messages` / `llm.build_request` / `stream_with_retry` / `fold_chunks` / `_run_tools` / `_maybe_compact` |
| `ToolExecutor.run` | `run_batch`（由 `_run_tools` 调） | `Policy.check` / `_pre_execute` / `_ask` / `_execute` / `_post_execute` / `_maybe_spill` |
| `Policy.check` | `ToolExecutor.run` + `ToolExecutor._parallelizable` | 无（纯判定） |
| `SessionLog.append` | Agent 各 `*_message` / `*_start` / `*_end` 方法、`SessionGoalService.apply`、repair、`api.py::_run_command` | `SessionStore.append` → `JsonlStore` 内存缓冲 |
| `SessionLog.flush` | turn 边界、工具执行前、压缩后 | `JsonlStore.flush(durable)` |
| `fold_surface_nodes` | `Agent._messages`、`Compactor.plan`、`projection`、`repair` | 无（纯函数） |
| `ContextBuilder.build` | `Agent._messages` | `group_node_units` / `keep_last_images` / `estimate_chars`（纯函数） |
| `LlmRegistry.prepare/build_request` | `Agent._drive`、`Compactor.summarize`、`Runtime.create` | `adapter_for`（选 provider） |
| `stream_with_retry` | `Agent._drive` | `LlmAdapter.stream`（`OpenAiCompatAdapter`）/ `on_retry → log.llm_retry` |
| `ProjectionRegistry.compute_all` | `api.py` 会话列表 / 状态角标 | 10 个纯函数投影 |
| `Runtime.create` | `api.py` lifespan、`cli.py::main`、`desktop.py::main` | 见 §2.2 装配链 |
| `Runtime.agent/rebind_agent` | `api.py::_resident`、子代理 spawner、CLI | `_turn_deps` → `ToolExecutor` + services |

---

## 4. 数据流（简述，详见 `DATA_FLOW.md`）

1. **事实流**：用户输入 → `SessionLog.append` → `JsonlStore` JSONL（append-only）→ 每次请求 `fold_surface` 重放 → `ContextBuilder` 裁剪 → 模型。
2. **广播流**：运行时状态 → `TypedEventBus.emit` → SSE / CLI 渲染 / UI 角标（**不落盘**）。
3. **决策流**：`Policy.check` 独立于模型；`ask` 走 Approver（HTTP `ApprovalBroker` / CLI `ConsoleApprover`），无 approver → deny（fail-closed）。
4. **副作用流**：tool body → `core/execution`（LocalExecution / Workspace 路径监狱）或 World store（Home/Mobile/Web...）→ 真实世界。

---

## 5. 变更影响面速查（"改 X 会波及谁"）

| 改动 | 直接波及 | 守门测试 |
|---|---|---|
| 加一个内置工具 | `builtin/__init__.py`、`Runtime.create` 注册 | `test_tools.py` / `test_docs_layout.py` |
| 加一个 World | 新建六件套 + `Runtime.create` 注册 + `worlds.json` | `test_worlds.py` / `test_layering.py` |
| 加一种会话事件 | `session/events.py` 闭集 + `log.py` 构造 + `surface.py` 投影 + `repair.py` | `test_session.py` / `test_recovery.py` |
| 改 prompt | `runtime/prompt.py` 的 `IDENTITY`/`RULES`；world 约束走 `extra_rules` | `test_agent_loop.py` |
| 改步数/压缩/重试 | `AgentConfig` / `_compactor_for` / `retry.py` | `test_turn_budget.py` / `test_compaction.py` / `test_llm_retry.py` |
| 加 stage handler | `Runtime.create` 里 `bus.on("tools/*")` | `test_stages.py`（生产注册点须 ≥1，G6） |
| 引入外部事件 | `inbox.py` + `events.py` + `Agent.inject` + `api.py` | `test_inbound.py`（新增落盘断言，A1） |
| 引入跨 World 编排 | `WorldGroup` 能力声明 + 新投影 + 分发器 | `test_cross_world.py`（新增，A3） |
