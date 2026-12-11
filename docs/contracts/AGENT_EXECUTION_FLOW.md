# 真实 Agent 执行流程追踪

> 快照 2026-12-11。**从真实入口追到最终响应**，每一步给文件路径、类、方法、行号、输入输出与下一步调用者。
> 标记：`[代码]` 源码直接确认 · `[测试]` 测试证明 · `[推断]` 静态调用关系 ·
> `[待验证]` 需运行时确认 · `UNKNOWN` 当前无法确认。
>
> 本次**没有执行任何会改变设备或外部服务状态的任务**；所有结论来自源码与测试。

---

## 0. 三条入口，不是一条

| 入口 | 起点 | 装配方式 | 常驻 Agent |
|---|---|---|---|
| HTTP | `api.py::create_app():254` → lifespan `Runtime.create()` | `Runtime.agent()` | **是**：`state.residents`（`:248`） |
| CLI | `cli.py::main():345` | `Runtime.create()` → `build_agent()` | 否，每次新建 |
| Desktop | `app/product/desktop.py` | UNKNOWN（未逐行确认） | UNKNOWN |

三者**汇合点**都是 `Agent.run_turn():312` → `Agent._drive():514`。
下面主链以 HTTP 为例，因为它是唯一有常驻 Agent 与 SSE 的路径，也最复杂。

---

## 1. 启动阶段（无用户请求时）

| 步 | 文件 : 行 | 类 / 方法 | 输入 → 输出 | 下一步 |
|---|---|---|---|---|
| S0 | `api.py:254` | `create_app()` | `Settings?` → FastAPI app | lifespan 触发 S1 |
| S1 | `runtime.py:181` | `Runtime.create()` | Settings → Runtime | 构造 LLM/execution/store/tools |
| S2 | `runtime.py:213-490` | `Runtime.create()` 内装配 | 配置 → `WorldGroup[]` | `ToolRegistry.extend()` |
| S3 | `runtime.py:477-480` | `_load_world_state()` | `.ua/worlds.json` → 开关覆盖 | 决定哪些工具注册 |
| S4 | `api.py:248` | `state.residents` | — | 准备缓存 `(log, agent)` |

**S2 的失败契约** `[代码]`：MQTT（`:225` 附近 `home_store.start()`）与 HA（`:probe()`）
配了却连不上 → **启动失败**，不静默降级 mock（注释 `:220` 附近）。
MCP 可选失败只写 ERROR 日志（`:333` 附近），除非 `required=True`。

---

## 2. 主链：一次带工具调用的任务

### 步骤 1：用户输入进入程序

- **位置**：`api.py:451` `send_message(session_id, payload)`（SSE 版 `:475` `stream()`）
- **输入**：session_id + 文本（可含 command）
- **动作**：取会话锁 → `_resident(rt, session_id, rebind=True)`（`:386`）→
  `commands.parse()` → `agent.send(text)` → `agent.run_turn()`
- **输出**：`dict` / `StreamingResponse`
- **下一步**：`Agent.send():245` → `SteeringInbox.push():42`
- **确认度**：`[代码]` + `[测试]`（`tests/test_product.py`）

### 步骤 2：输入进入 Session（成为事实）

- **位置**：`agent.py:331` `Agent._run_turn(items)`（由 `run_turn():312` 调用）
- **动作**：逐条 `self._log.user_message(item.text)`
- **失败处理**：写不进去 → `_inbox.return_items(items)`（`:57`）放回队首并重抛
- **输出**：`user/message` 事件（seq 递增）
- **下一步**：`turn/start` + `flush(durable=True)`
- **确认度**：`[代码]`

### 步骤 3：turn 状态初始化

- **位置**：`agent.py:331-370`
- **动作**：重置 `_steps=0`、`_drift`、`_drift_note`、`_step_notes`；
  `turn = last_turn()+1`；`executor.begin_turn(turn)`（**清上一轮授权记忆**）；
  `log.turn_start()` → `emit("agent/turn-start")`；`sources.observe(text)`；
  `spec = llm.prepare(selection)`；`await _maybe_compact(spec, turn)`
- **下一步**：`_drive(turn, spec, texts)`
- **确认度**：`[代码]`

### 步骤 4：Step 闸门

- **位置**：`agent.py:475` `_enter_step()` → `TypedEventBus.waterfall("agent/pre-step")`
- **输入**：`StepGate(session_id, turn, step, texts)`（`runtime/events.py:116`）
- **输出**：`StepGate` 或 `_StepBlocked`
- **副作用**：拒绝时 `step/start` **不写**，turn 以 `BLOCKED` + `steps=0` 结束
- **下一步**：`log.step_start()` + `emit("agent/step-start")`
- **确认度**：`[代码]` + `[测试]`（`tests/test_stages.py`）

### 步骤 5：Context 构建（含 system 入院）

- **位置**：`agent.py:832` `Agent._messages(spec)`
- **内部顺序** `[代码]`：
  1. `_admit_system():878` → 文本变了才 `log.system_message()`
  2. `fold_surface_nodes(log.events)`（`surface.py:42`）
  3. `ContextBuilder.build(nodes)`（`context.py:148`）——纯函数，返回 `BuiltContext`
  4. 有裁剪 → `log.context_trimmed()`（SurfaceReplace）→ **重新折一次**
- **输出**：`list[Message]`，system 固定第一位
- **下一步**：`llm.build_request(spec, messages, tool_specs, session_id=...)`
- **确认度**：`[代码]` + `[测试]`（压缩与裁剪测试）

### 步骤 6：Prompt 组装

- **位置**：`agent/runtime/prompt.py:101` `PromptBuilder.build(ctx)`（由 `_system_text()` 调用）
- **输入**：`PromptContext`（cwd / model / provider / `now=%Y-%m-%d` / platform / goal_note /
  drift_note / step_notes / sources / extra_rules）
- **输出**：`SystemMessage`；节序 = IDENTITY → RULES → 附加约束 → 运行环境 → 一次性提醒 → 来源
- **确定性**：文本不变 → `_admit_system` 不写新事件 → 前缀缓存有效
- **确认度**：`[代码]`

### 步骤 7：LLM 调用

- **位置**：`agent.py:514` `_drive()` 内 → `core/llm/registry.py:91` `build_request()` →
  `core/llm/retry.py::stream_with_retry()` → `adapter.stream()`
- **输入**：`LlmRequest`（含 messages、tools、session_id）
- **输出**：`AsyncIterator[StreamChunk]`；每 chunk 同时 `emit("agent/chunk")`
- **副作用**：重试时 `log.llm_retry()` + `emit("agent/retry")`
- **下一步**：`fold_chunks(chunks)`
- **确认度**：`[代码]` + `[测试]`（`tests/fakes/fake_llm.py` 同构模拟）

### 步骤 8：响应解析

- **位置**：`core/llm/fold.py::fold_chunks(chunks)`
- **输入**：7 种 StreamChunk
- **输出**：`Folded(message=AssistantMessage, finish=FinishReason, usage=Usage)`
- **规则**：usage 必须先于 finish；MAX_TOKENS 且无 tool_calls → `MAX_TOKENS`；
  协议违规 → `AgentError`
- **下一步**：`log.assistant_message(folded.message, usage=..., model=...)`（先落盘）
  → `emit("agent/assistant")`
- **确认度**：`[代码]`

### 步骤 9：判断工具调用

- **位置**：`agent.py:494+`（`folded.message.tool_calls`）
- **分支**：
  - 空 → `step_end` → `turn/end{COMPLETED}` → 走步骤 14
  - 非空 → `_run_tools(calls, turn, step)` → 步骤 10
- **确认度**：`[代码]`

### 步骤 10：工具调用落盘（先落盘再执行）

- **位置**：`agent.py:700` `_run_tools()`
- **动作**：对每次调用 `log.tool_call()` + `log.tool_start()` → `flush(durable=True)`
- **为什么不先执行**：崩溃后要靠这几条事件判断"跑没跑过"，两者恢复动作相反
- **下一步**：`executor.run_batch(list(calls), ctx)`
- **确认度**：`[代码]` + 不变量注释（`agent.py:14-21`）

### 步骤 11：Policy 检查与执行

- **位置**：`agent/tools/executor.py:131` `run()`
- **顺序** `[代码]`（详见 `FUNCTION_CATALOG.md` §6.2）：
  参数校验 → `_pre_execute():199`（waterfall，可改参）→ `Policy.check():108`
  → `_ask():329`（ask 时）→ `_execute():468` → `_validate_output()` →
  `_post_execute():264` → `_maybe_spill()` → `_finish():521`
- **关键**：pre-execute 在权限之前；ask 无 approver → 拒绝；post 崩溃不改变结果
- **下一步**：`ToolRun`
- **确认度**：`[代码]` + `[测试]`（`tests/test_stages.py`）

### 步骤 12：Execution → World → 真实设备

- **位置**：`agent/tools/executor.py::handler(ctx, args)` → `app/worlds/*/caps.py`
- **机制**：handler 是 `ToolDefinition` 闭包，捕获了具体 store（**动态注册**，非 import）
- **Home 例**：`home/caps.py:192` `act()` → `store.observe().find(target)` →
  检查可达 / 已达成 → `await store.turn_on(...)` → 校验状态 → `ActionResult` 五态
- **Mobile 例**：`mobile/caps.py::_action_outcome():1234` + `mobile/verify.py`
  → 动作前后快照 → 三轴判定
- **Execution 例**：`core/execution/local.py:86` `LocalExecution` + `Workspace:34`（路径监狱）
- **下一步**：`ToolOutcome` 回传给 executor
- **确认度**：`[代码]`（本轮**未执行**任何真实设备操作）

### 步骤 13：工具结果写回 Session

- **位置**：`agent.py:700` 后半段
- **动作**：构造 `ToolResultMessage` → `log.tool_result(..., arguments=run.arguments)` →
  `_persist_state_change()`（todo）→ `drift.record_call()` → `emit("agent/tool-finish")`
- **关键**：`run.arguments` 只在 pre-execute 改写过时非 None，
  于是"模型说了什么"与"实际跑了什么"都能回答
- **下一步**：回到步骤 4，进入下一个 step
- **确认度**：`[代码]`

### 步骤 14：最终响应返回用户

- **HTTP 非流式**：`TurnResult` → `send_message()` 返回 dict
- **HTTP 流式**：`EVENT_CHUNK` / `EVENT_ASSISTANT` / `EVENT_TURN_END` → SSE `StreamingResponse`
- **CLI**：`cli.py` 的 `ChunkHandler` 订阅同类广播并打印
- **确认度**：`[代码]`（SSE 事件订阅清单 `[待验证]`，需运行时抓包确认）

---

## 3. 其它路径差异

### CLI

`main():345` → `Runtime.create()` → `build_agent()` → `agent.send()` → `run_turn()`。
**没有 residents、没有 rebind、没有 SSE bus**（用 `cli.py` 自己的 handler）。

### HTTP `/inject`（不唤醒的注入）

`api.py:621` → `_resident(rebind=False)` → `agent.inject():251` → `NEXT_STEP` 队列。
**不调用 `run_turn()`**，文本留到下一个已被接纳的 step 边界才进上下文。
证据：`tests/test_inbound.py:65`（不唤醒）、`:88`（文本留到下一 turn）、
`:139`（在 step 边界被 claim）。

### HTTP `/steer`

`api.py` → `Agent.steer():249` → `NEXT_STEP`，**但会唤醒**（语义是"现在就看"）。
`tests/test_inbound.py:105` 验证空闲时 steer 被拒绝。

### 常驻 Agent 的取消令牌

`Agent.run_turn():312` `[工作区未提交]`：已用过的令牌被取消 → 换新令牌；
未用过的令牌被取消 → 照常中止。理由：避免"取消过一次，这个会话从此跑不动"。
证据：`tests/test_inbound.py:160`。

---

## 4. 无法静态确认的部分

| 项 | 状态 | 说明 |
|---|---|---|
| SSE 实际推送顺序与断连处理 | `[待验证]` | 事件订阅在 `api.py`，但需运行时观察 |
| Desktop 入口的装配路径 | `UNKNOWN` | `desktop.py` 未逐行确认 |
| MCP server 的真实工具调用链 | `[推断]` | 走 `ToolDefinition.handler` 闭包，但未起真实进程验证 |
| 真实设备动作是否到达硬件 | `[待验证]` | 本任务禁止执行改变设备状态的测试 |
| 中台 / 外部事件入站 | `UNKNOWN` | `external/event` 事件**不存在**，inbox 不落盘 |
| 前端如何消费 `/worlds` 与图表 contract | `[推断]` | 未做完整前端审查 |

---

## 5. 与任务书示意流程的差异

任务书给的链路是：
`用户输入 → Session → Context → Prompt → LLM → 响应解析 → Tool → Policy → Execution → World → 结果 → Session → 下一轮 → 最终回答`。

源码里的**三处不同**，以源码为准：

1. **Prompt 在 Context 之前**：`_messages()` 先 `_admit_system()`（写 system 事件），
   再折 surface、再装配 context。顺序不能换，否则模型看到的 system 无出处。
2. **Tool 之前还有一道落盘**：`tool/call` + `tool_start` 先 `flush(durable=True)`，
   然后才进 Policy/Execution。
3. **验证结果不在 Agent，在 World**：Agent 只提供 `ActionResult` 回传通道与
   `DriftDetector` 防打转提示，不替模型判断"动作是否生效"。

`[代码]` 证据：`agent.py:832`、`:700`；`home/caps.py:192`；`drift.py:14-15`。
