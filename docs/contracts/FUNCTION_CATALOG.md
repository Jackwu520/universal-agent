# 核心函数与方法目录（Agent 聚焦版）

> 源码快照 2026-12-11。全量统计：124 个 Python 文件、**400 个顶层函数 + 651 个类方法**
> （合计 1,051）。本文件深讲串起一次任务的 **22 个方法**；全量 AST 表格见同目录
> [`03_FUNCTION_CATALOG.md`](03_FUNCTION_CATALOG.md)。
>
> 标记：`[代码]` 源码直接确认 · `[测试]` 有测试覆盖 · `[推断]` 静态调用关系 ·
> `UNKNOWN` 未确认。行号是本快照行号。

---

## 0. 一眼看懂：两个"入口"和三条"路径"

| 路径 | 入口 | 是否常驻 Agent | 证据 |
|---|---|---|---|
| CLI | `app/product/cli.py::main():345` | 否，每次 new | `[代码]` |
| HTTP | `api.py::create_app():254` → `send_message():451` / `stream():475` | **是**（`residents`） | `[代码]` |
| Desktop | `app/product/desktop.py` | UNKNOWN（本次未逐行确认） | — |

三条路径最后都汇入 `Agent.run_turn()` / `Agent._drive()`。
**不要把它们混成一条虚构流程**——HTTP 多一层 `Runtime` 常驻与 `rebind`。

---

## 1. 启动与装配

### 1.1 `Runtime.create(settings, llm?, transport?, clock?) -> Runtime`

- **位置**：`app/product/runtime.py:181` · `[代码]`
- **输入**：`Settings`；可注入 `LlmRegistry`（测试用假 provider）、HTTP transport、Clock。
- **输出**：装配完毕的 `Runtime`。
- **步骤**：`LlmRegistry.from_env` → `Workspace` / `LocalExecution` → `SpillStore` →
  `MemoryStore` → `ToolRegistry` → `build_default_tools` → 各 World 的 store 与工具 →
  Connector / MCP → Skill / Attachment → `TypedEventBus` → 读 `.ua/worlds.json` 覆盖开关。
- **副作用**：启动 MQTT 客户端线程（`:225` 附近 `home_store.start()`）、
  HA 探测（`:probe()`）、MCP 子进程、创建附件目录。
- **失败契约**：MQTT / HA 配了却连不上 → **启动失败**，不降级到 mock（注释在 `:220` 附近）。
- **使用者**：`create_app()` 的 lifespan、CLI main、Desktop（推断）。

### 1.2 `Runtime.agent(log, ...) -> Agent` / `build_agent()`

- **位置**：`app/product/runtime.py:792` / `:807`（工作区行号） · `[代码]`
- **输入**：`SessionLog` + 本轮的 approver / permission / cancel / profile / tools。
- **输出**：新 `Agent`（或常驻 Agent 的 rebind 结果）。
- **关键装配**：构造 `ToolExecutor`（传**同一个 bus**，`:850` 附近）、
  `sources=[AgentsMdSource, SkillSource, MemorySource, ...]`、
  `extra_rules`（web 场景的 untrusted_observation 规则）。
- **使用者**：HTTP `_resident():386`、CLI、子代理 spawner。

### 1.3 `Agent.__init__(...)`

- **位置**：`agent/runtime/agent.py:163`（类）· `[代码]`
- **输入**：`log / llm / executor` 必填；`prompt / context / bus / selection / sources /
  services / cancel / clock / config / extra_rules` 可选。
- **重要内部动作**：
  - `_admitted_system = log.last_system_text()`（续接会话不白写 system）
  - `_context_injected = context is not None`（`rebind` 不许覆盖显式装配）
  - `_compactor = _compactor_for(config)`（阈值集中在 `_compactor_for():150`）
  - `_running = False`、`_cancel_used = False`（工作区新增，常驻所需）
- **副作用**：无外部副作用；造 `SessionGoalService` 并塞进 `services["goal"]`。

---

## 2. 用户消息入口

### 2.1 HTTP `send_message(session_id, payload)` / `stream(...)`

- **位置**：`api.py:451` / `:475` · `[代码]`
- **输入**：`session_id`、`SendMessage`（文本 + 可选 command）。
- **输出**：`dict` / `StreamingResponse`。
- **步骤**：取会话锁 → `_resident(rt, session_id, rebind=True)` → `commands.parse()` →
  `agent.send()` → `agent.run_turn()`；`stream` 额外注入 SSE 监听
  （`TypedEventBus.on`，监听 chunk / assistant / turn-end）。
- **下一步调用者**：`Agent.send()` → `SteeringInbox.push()`。

### 2.2 HTTP `_resident(rt, session_id, rebind=True)` `[工作区未提交]`

- **位置**：`api.py:386` · `[代码]`
- **输入**：session_id、`rebind` 开关。
- **输出**：`(SessionLog, Agent)` 常驻对。
- **步骤**：命中 `state.residents`（`api.py:248` 的 OrderedDict）则 `move_to_end`；
  否则从 store 加载 log → `rt.build_agent()` → 缓存。
- **关键**：`rebind=False` 用于 `/inject`——**不启动 turn 就不许换参数**
  （正在跑的 Agent 换执行器会让同一轮看到两套策略）。
- **淘汰**：`_evict_residents():432` 只淘汰空闲会话，不淘汰正在跑 turn 的。

### 2.3 `Agent.send / steer / inject`

- **位置**：`agent.py:245` / `:249` / `:251` · `[代码]`
- **三者区别**：

| 方法 | 队列 | 唤醒 | 语义 |
|---|---|---|---|
| `send` | `NEXT_TURN` | 是 | 新一轮任务 |
| `steer` | `NEXT_STEP` | 是 | "重要，现在就看" |
| `inject` | `NEXT_STEP` | **否** | "顺便告诉你，忙完再说" |

- **inject 的落点**：`inbox.push(...)`；**未落盘**，`UNKNOWN` 外部事件路径。
- **测试**：`tests/test_inbound.py::65`（inject 不唤醒空闲 Agent）、`:88`（文本留到下一 turn）。

---

## 3. turn 与 step 循环

### 3.1 `Agent.run_turn() -> TurnResult | None`

- **位置**：`agent.py:312` · `[代码][测试]`
- **输入**：无（从 `_inbox.claim_turn()` 取）；**无输入返回 None**。
- **输出**：`TurnResult`（含 reason / steps / text / usage / error）。
- **步骤**：claim → `cancel` 一次性令牌处理 → `_running=True` → `_run_turn(items)` → finally 复位。
- **副作用**：写 `turn/start`、`turn/end`，flush durable，广播两条运行时事件。
- **下一步调用者**：调用方（`api.py` / CLI / `run_until_idle`）。

### 3.2 `Agent._run_turn(items) -> TurnResult` `[工作区未提交]`

- **位置**：`agent.py:331` · `[代码]`
- **输入**：本轮认领的 `list[InboxItem]`。
- **步骤**：逐条 `log.user_message()`（写失败 → `return_items` 放回队列）→
  重置 steps / drift / step_notes → `turn = last_turn()+1` →
  `executor.begin_turn(turn)`（清授权记忆）→ `turn_start` + flush → `emit` →
  `sources.observe()` → `llm.prepare()` → `_maybe_compact()` → `_drive()`。
- **异常路径**：`Cancelled` 包成 `TurnResult{ABORTED}`；其他异常仍保证写 `turn/end`（不变量 3）。

### 3.3 `Agent._drive(turn, spec, texts) -> TurnResult`

- **位置**：`agent.py:514` · `[代码][测试]`
- **输入**：turn 号、`CallSpec`、本轮文本列表。
- **循环体**（`while self._steps < max_steps`）：
  1. `_enter_step()` → 拒绝则 BLOCKED 且 steps 不增
  2. `log.step_start()` + `emit("agent/step-start")`
  3. 消费 `claim_step()` 的插话 → 落盘
  4. `_messages(spec)` → `llm.build_request()`
  5. `stream_with_retry(...)` → 每个 chunk `emit("agent/chunk")`
  6. `fold_chunks(chunks)` → `log.assistant_message()` → `emit("agent/assistant")`
  7. 无 tool_calls → COMPLETED；有 → `_run_tools()` → 下一轮循环
- **溢出恢复**：`ErrorCode.CONTEXT_OVERFLOW` 且未降级过 → `_maybe_compact(force=True)` + `continue`。
- **返回**：`COMPLETED / MAX_TOKENS / BLOCKED / ABORTED / ERROR`。

### 3.4 `Agent._enter_step(turn, step, texts) -> StepGate`

- **位置**：`agent.py:475` · `[代码][测试]`
- **输入**：turn / step / 本轮文本。
- **输出**：`StepGate`（`events.py:116`）。
- **步骤**：`bus.waterfall("agent/pre-step", gate)`；异常 → `_StepBlocked`；
  返回值类型错 → 也拒绝。
- **副作用**：无落盘；gate.notes 由 `_drive` 写进 `self._step_notes`，下一步 system 体现。
- **测试**：`tests/test_stages.py::test_pre_step_can_block_before_any_step_exists`。

---

## 4. Context 与 Prompt

### 4.1 `Agent._messages(spec) -> list[Message]`

- **位置**：`agent.py:832` · `[代码][测试]`
- **输入**：`CallSpec`。
- **输出**：这一步真正发给模型的消息（system 在第一位）。
- **步骤**（docstring 在 `:833-847`）：
  1. `_admit_system(spec)` —— 文本变了才写 `system/message`
  2. `fold_surface_nodes(self._log.events)` —— 从日志折节点
  3. `ContextBuilder.build(nodes)` —— 纯函数装配 + `dropped_seqs`
  4. 有裁剪 → `log.context_trimmed(...)` → **重新折一次**
- **为什么重折**：裁剪必须是一条 surface 事件才能在重放时复现；就地少发几条会让日志无法解释。
- **测试**：`tests/test_runtime_extras.py`、`tests/test_compaction.py::assert_no_silent_loss`。

### 4.2 `ContextBuilder.build(nodes) -> BuiltContext`

- **位置**：`agent/runtime/context.py:148` · `[代码][测试]`
- **输入**：`Sequence[tuple[int, Message]]`（带 seq 的节点）。
- **输出**：`BuiltContext(messages, dropped_units, dropped_seqs, dropped_chars)`。
- **步骤**：分离 system → `group_node_units()` 按"assistant(tool_calls)+tool 结果"分组 →
  从最新往前收窄图片（`KEEP_IMAGES=2`）→ 按字符预算从头丢整组 → 输出。
- **硬规则**：裁剪单位必须是"消息组"，不能切工具对、不能丢最后一条 user。
- **副作用**：**无**（纯函数）——这是"模型可见 ⟺ 已记录"成立的全部理由。

### 4.3 `PromptBuilder.build(ctx) -> SystemMessage`

- **位置**：`agent/runtime/prompt.py:101`（类）/ `:103`（build）· `[代码]`
- **输入**：`PromptContext`（cwd、model、provider、now、platform、goal_note、drift_note、
  step_notes、sources、extra_rules）。
- **输出**：`SystemMessage`。
- **节序**：IDENTITY → RULES → 附加约束 → 运行环境 → 一次性提醒 → 来源。
- **确定性**：`Agent._system_text()` 把 now 降到日期（`%Y-%m-%d`）；
  文本不变就不写新 system 事件，前缀缓存才打得中。

---

## 5. LLM 与结果解析

### 5.1 `LlmRegistry.prepare(selection) -> CallSpec` / `build_request(...)`

- **位置**：`core/llm/registry.py:81` / `:91` · `[代码]`
- **build_request 输入**：`spec`、`messages`、`tool_specs`、`session_id`。
- **输出**：`LlmRequest`（session_id 必带，网关靠它路由）。
- **调用者**：`Agent._drive()`、`Compactor.summarize()`。

### 5.2 `stream_with_retry(opener, policy, cancel, on_retry)`

- **位置**：`core/llm/retry.py` · `[代码][测试]`
- **输入**：打开流的 callable、重试策略、取消令牌、回调。
- **输出**：`AsyncIterator[StreamChunk]`。
- **副作用**：重试时调 `on_retry` → `log.llm_retry()` 落盘 + `emit("agent/retry")`。
- **关键**：`Cancelled` 是 BaseException，不被重试逻辑吞掉。

### 5.3 `fold_chunks(chunks) -> Folded`

- **位置**：`core/llm/fold.py` · `[代码][测试]`
- **输入**：7 种 `StreamChunk`（block-start / text-delta / reasoning-delta / tool-call-delta /
  block-end / usage / finish）。
- **输出**：`AssistantMessage` + `FinishReason` + `Usage`。
- **规则**：usage 必须先于 finish；`max_tokens` 且无 tool_calls → MAX_TOKENS；
  流协议违规 → `AgentError`。
- **下一步**：`Agent._drive()` 先落 assistant 再看 `folded.message.tool_calls`。

---

## 6. 工具执行与权限

### 6.1 `ToolRegistry.schemas() -> list[ToolSchema]`

- **位置**：`agent/tools/registry.py:35` · `[代码]`
- **调用者**：`Agent._tool_specs():500`，随后各 `ContextSource.filter_tools()` 收窄。
- **关键**：只允许取交集，不允许凭空加名（注释在 `prompt.py::filter_tools`）。
- **测试**：`tests/test_tools.py` 等。

### 6.2 `ToolExecutor.run(call, ctx) -> ToolRun`

- **位置**：`agent/tools/executor.py:131` · `[代码][测试]`
- **输入**：`ToolCallBlock`（模型给的调用）、`ToolContext`（session/turn/step/cancel/services）。
- **输出**：`ToolRun`（outcome + decision + duration_ms + 可选 arguments）。
- **完整步骤**：
  1. 注册表查定义 → 不存在则 `TOOL_NOT_FOUND`
  2. `arguments_error` / pydantic 校验 → `TOOL_INVALID_ARGUMENTS`
  3. `_pre_execute()` → 可改参 / 拒绝
  4. `Policy.check(定义名, 实际参数, danger)` → deny / ask
  5. `_ask()`（ask 时）→ 无 approver / 超时 / 异常一律拒绝
  6. `_execute()` → `_guard()` 超时与取消
  7. `_validate_output()` → `output_model` 结构校验（失败不判工具失败）
  8. `_post_execute()` → 可屏蔽 / 替换
  9. `_maybe_spill()` → 超长落盘
  10. `_finish()` → `ToolRun`
- **副作用**：执行真实工具（可能改文件 / 发命令 / 操作设备）。

### 6.3 `ToolExecutor._pre_execute()` / `_post_execute()`

- **位置**：`executor.py:199` / `:264` · `[代码][测试]`
- **pre 输入**：`ToolCallStage`；输出 `(arguments, parsed)` 或 `_StageFailure`。
- **pre 关键**：改写后**重新校验**参数；policy 用的是改写后的值；审批弹窗也显示改写后的值。
- **post 关键**：钩子自己崩了**按原样返回**——副作用已发生，报 error 会诱导模型重试真实动作。
- **测试**：`tests/test_stages.py`（7 项）。

### 6.4 `Policy.check(name, arguments, danger) -> Decision`

- **位置**：`core/policy/permission.py:108` · `[代码][测试]`
- **输入**：工具名、实际参数、危险等级。
- **输出**：`Decision(kind ∈ allow/deny/ask)`。
- **调用点**：`ToolExecutor.run():?` 与 `_parallelizable():174`（批量并发判定）。
- **副作用**：无；审批交互由 `ToolExecutor._ask():329` 完成。

### 6.5 `Agent._run_tools(calls, turn, step)`

- **位置**：`agent.py:700` · `[代码][测试]`
- **步骤**：先给每次调用写 `tool/call` + `tool/start` 并 `flush(durable=True)` →
  `run_batch()` → 逐条构造 `ToolResultMessage` → `log.tool_result()` →
  `_persist_state_change()`（todo）→ `drift.record_call()` → `emit("agent/tool-finish")` →
  整批后 `drift.record_plan()` + `_raise_drift()`。
- **不变量**：**先落盘再执行**——崩溃后能判断"这个调用到底跑没跑"。

---

## 7. 收尾与返回

### 7.1 `Agent._admit_system(spec)`

- **位置**：`agent.py:878` · `[代码][测试]`
- **输入**：`CallSpec`（用于 `_system_text()` 取模型名）。
- **逻辑**：`text == self._admitted_system` 就不写；不同才 `log.system_message(text)`。
- **副作用**：写 `system/message` 事件；覆盖旧 system（fold 里单例、固定队首）。

### 7.2 `SessionLog.flush(durable=False)`

- **位置**：`core/session/log.py:155` · `[代码]`
- **调用时机**：turn 边界、工具执行前、压缩后。
- **作用**：把事件刷到 `JsonlStore`；`durable=True` 要求落盘确认。

### 7.3 最终响应回到用户

- **HTTP**：`Agent.run_turn()` 的 `TurnResult` → `send_message()` 返回 dict；
  `stream()` 从 `EVENT_ASSISTANT` / `EVENT_CHUNK` / `EVENT_TURN_END` 推 SSE。
- **CLI**：`cli.py` 的 `ChunkHandler` 订阅同类事件，实时打印。
- **关键**：流式 token 走**广播**（不落盘），完整 assistant 消息走**事实事件**（落盘）。
