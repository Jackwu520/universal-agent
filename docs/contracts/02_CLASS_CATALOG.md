# 02 · 类目录

> AST 快照 2026-12-11。提取范围：`src/universal_agent/**/*.py`，124 个文件。
> **328 个类**，其中 238 个有显式基类。
> 装饰器：`property` 65 / `classmethod` 8 / `staticmethod` 4 / pydantic 校验器 7。
> 行号是快照行号；检索时以「文件 + 类名」为主键。
> `[工作区未提交]` 标记当前工作区相对 HEAD 的新增内容（常驻 Agent 相关）。

---

## 0. 怎么读这份目录

类分三类，存在意义不同，不要混为一谈：

| 类型 | 判定方式 | 例子 | 为什么存在 |
|---|---|---|---|
| **行为类** | 有业务方法、持有状态 | `Agent` / `ToolExecutor` / `SessionLog` | 真正干活的对象 |
| **数据契约类** | 继承 `StrictModel` / `BaseModel`，只有字段 | `ToolOutcome` / `TurnResult` / `McpCallResult` | 跨层传递时保证形状一致 + 写入 JSONL 可序列化 |
| **协议 / 枚举类** | 继承 `Protocol` / `StrEnum`，或只有类型声明 | `HomeStore` / `MobileStore` / `CancelCause` | 定义接缝与闭集，不做实现 |

附录的自动生成表格按 `core` → `agent` → `app` 分组，逐文件列出「行号 · 类名 ← 基类 · docstring 首行」。
data class 的 docstring 首行为空时，只列名字——这**不表示它没用**，见上表判定口径。

---

## 1. 核心行为类详解

下面 20 个类是理解项目的主干。每个都给：位置、为什么存在、重要属性、重要方法、依赖、使用者、在 Agent 中的位置。

### 1.1 `Agent` — 执行循环本体

- **位置**：`src/universal_agent/agent/runtime/agent.py:163` `[部分方法工作区未提交]`
- **为什么存在**：把"折上下文 → 调模型 → 跑工具 → 落事实"这一个循环固定成不可绕过的骨架；所有不变量（先落盘再执行、assistant 必落盘、turn/end 必写、取消是 BaseException）都在这里守住。
- **重要属性**：`_log`、`_llm`、`_executor`、`_prompt`、`_context`、`_bus`、`_selection`、`_sources`、`_services`、`_goal`、`_inbox`、`_steps`、`_admitted_system`、`_drift`、`_step_notes`、`_compactor`；工作区新增 `_running`、`_cancel_used`、`_context_injected`。
- **重要方法**：
  - `run_turn():312` — 一个 turn 的入口：claim 输入 → 落 user → turn/start → 压缩 → `_drive` → turn/end。
  - `_run_turn():331` `[工作区未提交]` — 被 `run_turn` 包裹的实际执行体，负责 `_running` 标志与取消令牌的一次性重置。
  - `_drive():514` — step 循环：`_enter_step` → `_messages` → LLM 流 → `fold_chunks` → 落 assistant → `_run_tools` 或结束。
  - `_maybe_compact():401` — turn 开头的压缩判断；`force=True` 用于上游 400。
  - `_enter_step():475` — `bus.waterfall("agent/pre-step")`；拒绝时 turn 零 step。
  - `_messages():832` — system 入院 → surface 折叠 → 纯函数装配 → `context/trimmed` 事件 → 重折。
  - `_run_tools():700` — 先写 `tool/call` + `tool/start` 并 flush，再 `executor.run_batch`，再逐条落 `tool/result`。
  - `status:239` / `inject():251` / `rebind():264` `[工作区未提交]` — 常驻 Agent 的状态查询、不唤醒投递、跨 turn 换每轮参数。
- **继承**：无。
- **依赖**：`SessionLog`、`LlmRegistry`、`ToolExecutor`、`ContextBuilder`、`Compactor`、`TypedEventBus`、`SteeringInbox`、`DriftDetector`、`PromptBuilder`、`SessionGoalService`。
- **使用者**：`Runtime.build_agent/agent`（`app/product/runtime.py:792/807`）、`api.py`、`cli.py`；测试 `test_agent_loop.py` 等 11 个文件。
- **位置**：Agent Runtime 的核心，整个项目的中心节点。

### 1.2 `SessionLog` — 唯一事实写入口

- **位置**：`core/session/log.py:62`
- **为什么存在**：内存里没有 `messages` 列表；所有对话、工具、turn 事实都以 append-only 事件写入，surface 每次重算。这样崩溃恢复与"模型看到什么"可回放。
- **重要属性**：`_store`（`JsonlStore`）、`_events`、`_clock`、`meta`、`session_id`。
- **重要方法**：`create():81` / `load():106`（工厂）；`append():134`（所有写入的唯一出口）；`flush():155`；`system_message():160`、`user_message():187`、`assistant_message():191`、`tool_result():206`、`turn_start():228`、`turn_end():232`、`step_start():245`、`step_end():250`、`tool_call():254`；`surface():129`、`last_system_text():164`、`next_seq():126`。
- **依赖**：`SessionEventType` / 各 `Data` 模型（`session/events.py`）、`JsonlStore`、`SurfaceReplace`。
- **使用者**：`agent.py`、`api.py`、`export.py`、`runtime.py`、`session/goal.py`、`session/repair.py`（6 处）。
- **位置**：Core 事实层。`ContextBuilder`、`Compactor` 都只消费它的事件，不拥有它。

### 1.3 `ToolExecutor` — 工具执行的唯一流水线

- **位置**：`agent/tools/executor.py:80`
- **为什么存在**：权限判定只允许在这里发生；参数校验、拦截链、超时、取消、结果归一化统一实现，工具本身不重复。
- **重要属性**：`_registry`、`_policy`、`_approver`、`_bus`、`_spill`、`_approved`（本 turn 已批准工具集）、`_turn`。
- **重要方法**：`run():131`（单次完整流水线）；`run_batch():303`（全并发安全才并行）；`_pre_execute():199` / `_post_execute():264`（两个 waterfall stage）；`_ask():329`（审批，无 approver 按拒绝）；`_execute():468` / `_guard():489`（超时+取消）；`_validate_output():443`；`_maybe_spill():402`；`_finish():521`。
- **依赖**：`ToolRegistry`、`Policy`、`TypedEventBus`、`ToolCallStage` / `ToolResultStage`、`ToolOutcome`。
- **使用者**：`Agent`（`agent.py`）、`Runtime`（装配时构造并注入 bus）。
- **位置**：Agent Tools 层，被 Runtime 调用；不认识 World，只调用 `ToolDefinition.handler` 闭包。

### 1.4 `ToolDefinition` — 能力的四元绑定

- **位置**：`agent/tools/types.py:156`（`@dataclass(frozen=True)`）
- **为什么存在**：把 `name + description + args_model + danger` 绑成一个不可分割的注册单元；没有参数模型就只能手写 schema，没有危险等级权限就只能硬编码工具名白名单。
- **重要属性**：`name`、`description`、`args_model`、`handler`、`danger`、`concurrency_safe`、`timeout_s`、`source`、`parameters`、`output_model`、`always_confirm`、`spillable`、`target_type`、`world`。
- **重要方法**：`schema():188` — 生成给模型的 JSON Schema，有外部 `parameters` 就原样透传，否则从 pydantic 推导并去掉根 description。
- **依赖**：`ToolHandler`、`ToolContext`、`DangerLevel`。
- **使用者**：`ToolRegistry`、`build_*_tools()`（所有 World 与 builtin）、MCP / Connector 适配层。
- **位置**：工具契约核心；World 通过注册 `ToolDefinition` 接入 Agent，**不是 Agent 调 World**。

### 1.5 `ContextBuilder` — 纯函数装配器

- **位置**：`agent/runtime/context.py:139`
- **为什么存在**：同样的节点 + 同样的预算必须得到同样的消息；裁剪要报告"丢了哪些 seq"由日志写成 `context/trimmed`，而不是装配时改状态。
- **重要属性**：`_max_chars`、`_min_units`。
- **重要方法**：`build():148` → `BuiltContext(messages, dropped_units, dropped_seqs, dropped_chars)`；先按图预算收窄（`KEEP_IMAGES=2`），再按字符预算裁整组。
- **依赖**：`Message` 家族、`group_node_units()`、`estimate_chars()`。
- **使用者**：`Agent._messages()`、`Compactor.plan()`（共用分组规则）、测试 `test_context_budget.py`。
- **位置**：Agent Runtime，事实层投影的消费者。

### 1.6 `Compactor` — 摘要压缩

- **位置**：`agent/runtime/compact.py:112`
- **为什么存在**：跨 turn 累积撑爆上下文时，用一次 LLM 调用把最早一段换成摘要；失败就放弃，绝不遮蔽无摘要的原文。
- **重要属性**：`_threshold`、`_keep`、`_summary_chars`、`_summary_tokens`、`_transcript_chars`、`_retry`。
- **重要方法**：`plan():134`（system 被排除；按消息组切边界）；`summarize():206`（独立 `CallSpec`，`max_tokens` 至少 3072，必须传 session_id）；`_render():187`。
- **依赖**：`context.estimate_chars/is_tool_call_message`、`LlmRegistry`、`stream_with_retry`、`fold_chunks`。
- **使用者**：`Agent._maybe_compact()`。
- **位置**：Agent Runtime，与 `ContextBuilder` 是两种独立的"让上下文变短"路径（压缩可回放，裁剪靠 `context/trimmed`）。

### 1.7 `TypedEventBus` — 三档派发

- **位置**：`core/kernel/events.py:38`
- **为什么存在**：广播（UI 副本）与决策链（可改值/可拒绝）语义不同，混用会让"UI 崩了影响主流程"或"钩子改坏了被静默吞掉"。
- **重要属性**：`_handlers`、`_any`、`_failures`、`_logger`。
- **重要方法**：`on():52`（返回 unsubscribe）；`on_any():73`；`emit():86`（隔离异常）；`serial():93`（不隔离，**生产零调用**）；`waterfall():97`（返回非 None 的替换值）；`_snapshot():110`（拷贝避免遍历中改订阅）。
- **依赖**：无。
- **使用者**：`Agent`、`ToolExecutor`、`Runtime`、`api.py`、`cli.py`、`jobs.py`（6 处）。
- **位置**：Core Kernel；事实事件（`SessionLog`）与广播事件（bus）是两套，不可混。

### 1.8 `LlmRegistry` — 模型接入点

- **位置**：`core/llm/registry.py:37`
- **为什么存在**：provider 可插拔；`prepare()` 固定一次请求的模型/参数，`build_request()` 统一构造 `LlmRequest`（含 session_id）。
- **重要方法**：`register():45`、`set_default():64`、`default_selection():68`、`adapter_for():73`、`prepare():81`、`build_request():91`、`from_env():119`（按环境变量装配真实 provider）、`aclose():110`。
- **使用者**：`Agent`、`Compactor`、`api.py`、`Runtime`。
- **位置**：Core LLM；只被 Agent Runtime 与装配层使用，World 不碰。

### 1.9 `JsonlStore` — 会话持久化

- **位置**：`core/session/store.py:77`
- **为什么存在**：所有会话以 JSONL 一个文件一个会话落盘，meta 单独读写；同步写 + 异步包装，避免事件循环阻塞。
- **重要方法**：`create():95` / `load():132`；`append():110` / `flush():114`（内部 `_write_sync():122`）；`read_meta():183` / `update_meta():222`；`list_meta():197`；`delete():234`；`close():216`。
- **使用者**：`SessionLog`、`Runtime`。
- **位置**：Core 事实层的存储末端。

### 1.10 `ProjectionRegistry` — 派生视图注册表

- **位置**：`core/session/projection.py:27`
- **为什么存在**：会话列表、状态条、成本角标等需要"从事件算出来"，而不是另存一份状态导致漂移。
- **重要方法**：`register():32`、`compute():37`（按 `events[-1].seq` 缓存）、`compute_all():46`、`names():50`；`default_registry():54` 注册 10 个 key（title/status/message_count/last_turn/tool_call_count/usage/model/preview/todos/goal）。
- **使用者**：`agent.py`（todo/goal 快照）、`api.py`（会话列表视图）。
- **位置**：Core Session，事实层只读投影。

### 1.11 `Runtime` — 装配层（Host）

- **位置**：`app/product/runtime.py:129`
- **为什么存在**：唯一知道所有层的地方；CLI / HTTP / Desktop 只跟它打交道。它**不拥有对话状态**（state 在 `SessionLog`）。
- **重要属性**：`settings`、`llm`、`store`、`tools`、`skills`、`memory`、`execution`、`spill`、`home_store`、`exec_jobs`、`worlds`、`_agents`（工作区新增常驻表）。
- **重要方法**：`create():181`（装配全部 provider / World / 工具）；`new_session():769`、`open_session():785`、`list_sessions():788`；`build_agent():792` / `agent():807`（构造或取常驻 Agent）；`_turn_deps():865` / `rebind_agent():958` `[工作区未提交]`（每轮参数切换）；`set_world_enabled():726`；`_make_spawner():991`（子代理）。
- **使用者**：`api.py`、`cli.py`、`desktop.py` 间接。
- **位置**：App/Product，**不属于 Agent 核心**；它把 World、Adapter、Extension 组装成 Agent 可用的 `ToolRegistry`。

### 1.12 `SteeringInbox` / `InboxItem` — 输入队列

- **位置**：`agent/runtime/inbox.py:37` / `:29`
- **为什么存在**：Agent 跑 20 步时用户插话，要区分"下一轮再说"（next-turn）与"下一步边界插入"（next-step）；后者会打断当前计划，两者不能合成一个开关。
- **属性**：`_turn`、`_step` 两个 deque；`InboxItem(id, text, kind, source, created)`。
- **方法**：`push():42`、`claim_turn():51`、`claim_step():54`、`return_items():57`（写日志失败时放回）、`pending():67`、`peek():74`、`empty():78`、`_drain():82`。
- **位置**：Agent Runtime。**未落盘**——`external/event` 尚不存在，这是中台接入的障碍（见边界报告）。工作区新增 `Agent.inject()` 只改唤醒语义，没改持久化。

### 1.13 `DriftDetector` — 防打转

- **位置**：`agent/runtime/drift.py:51`
- **为什么存在**：目标是说出来的意图、todo 是说出来的计划，都可能写了不遵守；检测"同一调用重发"和"计划停滞"两种具体症状，只提示不自动纠正。
- **方法**：`record_call():66`（成功会清掉同签名计数）、`record_plan():78`、`after_step():87`、`detect():98`、`_repeat():111`、`_stall():130`。
- **使用者**：`agent.py`（`_drift.record_call/record_plan` → `_raise_drift():782`）。
- **位置**：Agent Runtime；不落盘（运行时观察，不是会话事实）。

### 1.14 `PromptBuilder` / `ContextSource` — 规则与扩展点

- **位置**：`agent/runtime/prompt.py:101` / `:53`
- **为什么存在**：system 必须确定性、分节；`ContextSource` 让技能/记忆/项目约定按同一协议贡献内容，不插队到规则前面。
- **`PromptBuilder.build():102`**：固定顺序 IDENTITY → RULES → 附加约束 → 环境 → 一次性提醒 → sources。
- **`ContextSource`**：`observe():64`（每轮输入后）、`contribute():67`（渲染时）、`filter_tools():70`（只允许收窄）。
- **实现者**：`SkillSource`（extensions/skill.py:214）、`MemorySource`（memory/store.py）、`AgentsMdSource`（agents_md.py:39）、`StaticSource`（product/profiles.py）。
- **位置**：Agent Runtime 的扩展接缝；Runtime 把它们装配进 `Agent(sources=[...])`。

### 1.15 `AgentsMdSource` — 项目约定加载

- **位置**：`agent/runtime/agents_md.py:39`
- **为什么存在**：模型需要知道仓库约定，但不能靠每轮重复；从 cwd 向上逐级找 AGENTS.md / CLAUDE.md，近的排后面（更具体），每轮开头 `observe()` 重读。
- **方法**：`_discover():108`（向上最多 8 层）、`_read():129`（单文件 8KB 上限）、`_load():74`（总预算 24KB，外层整份丢弃并记录）、`_label():143`。
- **使用者**：`Runtime.create()->build_agent()` 里 sources 的第一项。
- **位置**：Agent Runtime，通过 `ContextSource` 接入，不碰 session。

### 1.16 `HomeStore` / `MobileStore` — World 契约（Protocol）

- **位置**：`app/worlds/home/caps.py:44` / `app/worlds/mobile/caps.py:124`
- **为什么存在**：只说"能做什么"，不说"怎么做"；换实现（内存 → MQTT → HA / adb → Companion App）时 caps 不改。
- **差异是刻意的**：`HomeStore.observe()` 同步（状态由推送维护在缓存）；`MobileStore.observe()` async（屏幕必须现场抓）。共享的只有 `ActionResult` 五态，不共享接口形状。
- **实现者**：`MqttHomeStore`、`HaHomeStore`、`MockHomeStore`；`AdbMobileStore`、`FakeMobileStore`。
- **位置**：App/World 契约层；Agent 只认识由它生成的 `ToolDefinition`，不认识这些类。

### 1.17 `ToolOutcome` / `ActionResult` — 结果契约

- **位置**：`agent/tools/types.py:91` / `:52`
- **为什么存在**：`content` 给模型读、`value` 给 UI 渲染、`action` 说"副作用到底成没成"；三者分离，避免用同一份文本两头不讨好。
- **`ActionResult.status` 五态**：`succeeded / failed / unreachable / timeout / mismatch`；`mismatch` 最重要——命令生效但设备没动，重发无用。
- **使用者**：所有工具、World 验证层、`ToolResultMessage` 构造、`tool/result` 事件。

### 1.18 `Workspace` / `LocalExecution` — 副作用出口

- **位置**：`core/execution/local.py:34` / `:86`
- **为什么存在**：文件与命令是真实副作用，必须有唯一出口做路径监狱与输出上限；工具实现不许自己拼绝对路径。
- **方法**：`Workspace.resolve():61`（越界检查）、`switch():46`；`LocalExecution.read_text():101`、`write_text():112`、`list_dir():119`、`glob():130`、`start():137`（后台命令）、`run():154`。
- **使用者**：`builtin/files.py`、`builtin/shell.py`、`api.py`、`desktop.py`、`Runtime`。
- **位置**：Core/Execution；被 tools 与 product 使用，本身不认识 Agent。

### 1.19 `WorldGroup` — 能力组开关

- **位置**：`app/product/runtime.py:103`
- **为什么存在**：`build_*_tools()` 装完就把 definitions 丢了；留一份引用才能整体开关（开关只影响模型看不看得到，不碰后台连接）。
- **属性**：`name`、`label`、`detail`、`definitions`、`enabled`、`available`。
- **使用者**：`Runtime.create()` 装配、`world_status()` / `set_world_enabled()`、API `/worlds`。

### 1.20 `AgentStatus` / `AgentConfig` `[工作区未提交]`

- **位置**：`agent/runtime/agent.py:141` / `:130`
- **为什么存在**：`AgentStatus` 回答"agent 现在在忙吗"——外部投递消息不再靠撞 409 探测；`AgentConfig` 把 max_steps / max_chars / retry / compaction 比例集中成配置对象，`_compactor_for()` 让构造与 `rebind()` 共用同一套阈值算法。
- **使用者**：`api.py::_resident` / `session_status` / `steer` / `inject`、`Runtime.rebind_agent()`。

---

## 2. 数据契约类速查（为什么它们存在）

这些类没有行为方法，但**不是无用的包装**：

| 类 | 位置 | 存在的理由 |
|---|---|---|
| `StrictModel` | `core/llm/types.py` | 全项目数据模型基类，`extra="forbid"`；防止多写字段被静默接受 |
| `SessionEvent` / 各 `*Data` | `core/session/events.py` | append-only 事件形状固定；`model_dump` 后写 JSONL 可无损回读 |
| `ToolSchema` | `core/llm/types.py` | 发给 provider 的工具描述，由 `ToolDefinition.schema()` 生成 |
| `BuiltContext` | `agent/runtime/context.py:118` | 纯函数装配结果 + 丢弃报告；`dropped_seqs` 是 `context/trimmed` 的输入 |
| `CompactionPlan` | `agent/runtime/compact.py:69` | 压缩区间 + transcript + 收益预估，把"判断"与"执行"分开 |
| `ToolRun` | `agent/tools/executor.py` | 单次工具执行的产物（outcome / decision / duration / 改写后的 arguments） |
| `ToolCallStage` / `ToolResultStage` | `agent/tools/stages.py` | 两个 waterfall stage 的载荷类型；带 `frozen` 保证不被偷偷改 |
| `StepGate` | `agent/runtime/events.py` | `agent/pre-step` 的决策载荷；notes 进 system 且可回放 |
| `JobInfo` / `JobState` | `agent/runtime/jobs.py` | 会话内后台任务的可序列化状态 |
| `ExecHandle` / `OutputSlice` | `core/execution/handles.py` | 后台命令的"读把手"，避免超时就杀掉重跑 |

---

## 3. 附录：全量类清单（AST 自动生成）

> 下列表格由 `ast.parse` 遍历 `src/universal_agent/**/*.py` 生成，
> `←` 后是直接基类（不含 MRO 传递），摘要取 docstring 第一行。
> 空摘要多为 pydantic 数据模型或简单 dataclass，见 §2 的判定口径。


### execution


#### `src/universal_agent/core/execution/base.py` — 3 类 / 5 方法

- **L15 `ExecResult`** ← StrictModel
- **L28 `ShellRunner`** ← Protocol
- **L39 `FileSystem`** ← Protocol

#### `src/universal_agent/core/execution/handles.py` — 4 类 / 29 方法

- **L48 `OutputSlice`** ← object · 一次读取的结果，带"下一次从哪读"。
- **L66 `_Stream`** ← object · 一条输出流的保留缓冲。
- **L128 `ExecHandle`** ← object · 一条正在跑（或已结束）的命令。只由 `LocalExecution.start()` 创建。
- **L292 `ExecRegistry`** ← object · 本进程里所有"还在跑"的命令。给模型一个可以回头读的把手。

#### `src/universal_agent/core/execution/local.py` — 3 类 / 14 方法

- **L30 `ExecError`** ← AgentError
- **L34 `Workspace`** ← object · 一个根目录 + 越界检查。所有文件类工具都必须经过它，不允许自己拼 path。
- **L86 `LocalExecution`** ← object

#### `src/universal_agent/core/execution/output.py` — 1 类 / 3 方法

- **L24 `StreamDecoder`** ← object · 把字节流增量解成文本。

### extensions


#### `src/universal_agent/agent/extensions/connector.py` — 4 类 / 6 方法

- **L27 `ConnectorError`** ← AgentError
- **L31 `HttpToolSpec`** ← StrictModel
- **L43 `ConnectorSpec`** ← StrictModel
- **L52 `HttpConnector`** ← object

#### `src/universal_agent/agent/extensions/mcp.py` — 8 类 / 14 方法

- **L106 `McpError`** ← AgentError
- **L110 `McpTimeout`** ← AgentError
- **L114 `McpToolInfo`** ← StrictModel
- **L120 `McpImagePayload`** ← StrictModel · `content` 数组里的一个 `image` 块。
- **L132 `McpCallResult`** ← StrictModel
- **L140 `McpStdioClient`** ← object
- **L452 `McpToolArgs`** ← BaseModel · MCP 工具的参数由 server 自己校验，这里只做透传。
- **L574 `McpServerSpec`** ← StrictModel · 一个 MCP server 的声明式配置（`UA_MCP_SERVERS_FILE` 的每一项）。

#### `src/universal_agent/agent/extensions/skill.py` — 6 类 / 18 方法

- **L36 `SkillError`** ← AgentError
- **L41 `Skill`** ← object
- **L55 `_Frontmatter`** ← object
- **L119 `SkillLoadError`** ← object · 一份没能加载的 SKILL.md，带着路径与原因。
- **L132 `SkillRegistry`** ← object
- **L214 `SkillSource`** ← ContextSource · 把已激活的技能注入 system prompt。

#### `src/universal_agent/agent/extensions/skill_install.py` — 1 类 / 0 方法

- **L115 `InstallSkillArgs`** ← BaseModel

### kernel


#### `src/universal_agent/core/kernel/cancel.py` — 3 类 / 11 方法

- **L24 `CancelCause`** ← StrEnum
- **L31 `Cancelled`** ← BaseException · 取消信号。
- **L47 `CancelToken`** ← object · 一次性、幂等的取消令牌，支持父子级联。

#### `src/universal_agent/core/kernel/clock.py` — 3 类 / 8 方法

- **L15 `Clock`** ← Protocol
- **L25 `SystemClock`** ← object
- **L33 `FrozenClock`** ← object · 测试用：时间只在 `advance()` 时前进。

#### `src/universal_agent/core/kernel/container.py` — 4 类 / 12 方法

- **L26 `_Entry`** ← object
- **L32 `ServiceResolutionError`** ← LookupError
- **L38 `ServiceCycleError`** ← RuntimeError
- **L44 `ServiceContainer`** ← object · 注册表 + 生命周期。

#### `src/universal_agent/core/kernel/errors.py` — 5 类 / 3 方法

- **L19 `ErrorCode`** ← StrEnum · 错误码闭集。命名规则：`领域_具体原因`，全大写。
- **L71 `AgentError`** ← Exception · 所有可归因错误的基类。
- **L114 `ConfigError`** ← AgentError
- **L118 `LlmError`** ← AgentError · LLM 层错误。
- **L128 `SessionError`** ← AgentError

#### `src/universal_agent/core/kernel/events.py` — 2 类 / 11 方法

- **L30 `DispatchFailure`** ← object · `emit` 期间被隔离的监听者异常，供测试与可观测性断言。
- **L38 `TypedEventBus`** ← object

#### `src/universal_agent/core/kernel/goal.py` — 6 类 / 3 方法

- **L40 `GoalPhase`** ← StrEnum · 相位。四个值对应四种**不同的下一步**，不是"错误分类"。
- **L49 `GoalAction`** ← StrEnum
- **L59 `Goal`** ← BaseModel · 当前目标的全量快照。
- **L82 `GoalError`** ← AgentError
- **L86 `GoalStaleError`** ← GoalError · 修订号不匹配：调用方手里的视图已经过期。
- **L93 `GoalService`** ← Protocol · 工具看到的目标服务。

#### `src/universal_agent/core/kernel/todo.py` — 2 类 / 0 方法

- **L21 `TodoStatus`** ← StrEnum
- **L27 `TodoItem`** ← BaseModel

### llm


#### `src/universal_agent/core/llm/adapter.py` — 1 类 / 1 方法

- **L17 `LlmAdapter`** ← Protocol

#### `src/universal_agent/core/llm/fold.py` — 2 类 / 0 方法

- **L44 `FoldedStream`** ← StrictModel
- **L52 `_Builder`** ← object

#### `src/universal_agent/core/llm/meter.py` — 2 类 / 4 方法

- **L13 `MeterSnapshot`** ← StrictModel
- **L23 `TokenMeter`** ← object

#### `src/universal_agent/core/llm/openai_compat.py` — 3 类 / 6 方法

- **L78 `OpenAiCompatConfig`** ← StrictModel
- **L89 `OpenAiCompatAdapter`** ← object
- **L457 `_Picture`** ← NamedTuple · 一张已经读成 URL 的图，和它所属的工具调用 id。

#### `src/universal_agent/core/llm/registry.py` — 3 类 / 9 方法

- **L24 `ModelSelection`** ← StrictModel
- **L30 `CallSpec`** ← StrictModel
- **L37 `LlmRegistry`** ← object

#### `src/universal_agent/core/llm/retry.py` — 2 类 / 0 方法

- **L22 `RetryPolicy`** ← StrictModel
- **L29 `RetryRecord`** ← object

#### `src/universal_agent/core/llm/types.py` — 23 类 / 10 方法

- **L27 `StrictModel`** ← BaseModel · 核心类型禁止未知字段：多出来的字段通常意味着适配器写错了，静默忽略会掩盖 bug。
- **L36 `TextBlock`** ← StrictModel
- **L41 `ReasoningBlock`** ← StrictModel · 思维链。**只在流中与日志里存在，不回传给 provider**（多数 API 不接受它）。
- **L48 `ToolCallBlock`** ← StrictModel
- **L58 `ImageBlock`** ← StrictModel
- **L65 `WidgetBlock`** ← StrictModel · **只给 UI 看**的内联图表。
- **L88 `FinishReason`** ← StrEnum
- **L96 `Usage`** ← StrictModel
- **L116 `SystemMessage`** ← StrictModel
- **L125 `DeveloperMessage`** ← StrictModel
- **L134 `UserMessage`** ← StrictModel
- **L143 `AssistantMessage`** ← StrictModel
- **L159 `ToolResultMessage`** ← StrictModel · 工具结果。
- **L197 `LlmErrorInfo`** ← StrictModel · 可序列化的错误快照，用于 `finish` chunk 与 `turn/end{error}`。
- **L204 `BlockStart`** ← StrictModel
- **L210 `TextDelta`** ← StrictModel
- **L216 `ReasoningDelta`** ← StrictModel
- **L222 `ToolCallDelta`** ← StrictModel · 工具调用增量。
- **L236 `BlockEnd`** ← StrictModel
- **L241 `UsageChunk`** ← StrictModel
- **L246 `FinishChunk`** ← StrictModel
- **L261 `ToolSchema`** ← StrictModel · 发给 provider 的工具描述。由 `tools` 层从 `ToolDefinition` 转换而来。
- **L269 `LlmRequest`** ← StrictModel

### memory


#### `src/universal_agent/agent/memory/store.py` — 5 类 / 10 方法

- **L31 `MemoryRecord`** ← StrictModel
- **L47 `MemoryStore`** ← object
- **L103 `MemorySource`** ← ContextSource
- **L135 `WriteArgs`** ← BaseModel
- **L139 `SearchArgs`** ← BaseModel

### observability


#### `src/universal_agent/core/observability/logging.py` — 2 类 / 2 方法

- **L17 `JsonFormatter`** ← logging.Formatter
- **L37 `HumanFormatter`** ← logging.Formatter

#### `src/universal_agent/core/observability/metrics.py` — 1 类 / 1 方法

- **L18 `SessionMetrics`** ← StrictModel

### policy


#### `src/universal_agent/core/policy/permission.py` — 9 类 / 7 方法

- **L25 `DangerLevel`** ← StrEnum · 按"能否改变外部世界"分级，不按工具类别分。
- **L38 `PermissionMode`** ← StrEnum
- **L45 `DecisionKind`** ← StrEnum
- **L51 `Decision`** ← StrictModel
- **L61 `Rule`** ← StrictModel · 一条策略规则。`tool` 与 `value_pattern` 都是 glob，最后匹配者胜出。
- **L88 `ApprovalRequest`** ← StrictModel
- **L97 `ApprovalOutcome`** ← StrictModel
- **L102 `Approver`** ← Protocol · 人工确认通道。CLI 用终端提示实现，Web 用前端弹窗实现，测试用脚本实现。
- **L108 `Policy`** ← object

### product


#### `src/universal_agent/app/product/api.py` — 11 类 / 6 方法

- **L132 `NewSession`** ← BaseModel
- **L136 `RenameSession`** ← BaseModel
- **L140 `SendMessage`** ← BaseModel
- **L152 `InboxText`** ← BaseModel · `/steer` 与 `/inject` 的请求体。
- **L167 `HomeAction`** ← BaseModel · 页面控制请求。动作名与世界层方法一一对应，不在 HTTP 层发明新动作。
- **L174 `ApprovalDecision`** ← BaseModel
- **L179 `WorldToggle`** ← BaseModel · 切换一组能力的开关（手机 / 家居 / 某个 MCP server）。
- **L185 `WorkspaceSwitchRequest`** ← BaseModel
- **L189 `SettingsPatch`** ← BaseModel · 前端设置页可改的字段。`api_key` 留空表示不改——掩码回显不能当新值写回去。
- **L203 `ApprovalBroker`** ← object · 把"工具在等审批"变成可查询、可答复的状态。
- **L240 `AppState`** ← object

#### `src/universal_agent/app/product/cli.py` — 2 类 / 8 方法

- **L41 `ConsoleRenderer`** ← object · 把运行时事件渲染成终端输出。只依赖事件，不碰 Agent 内部状态。
- **L99 `ConsoleApprover`** ← object · 终端确认。默认拒绝：回车即拒绝，必须显式输入 y。

#### `src/universal_agent/app/product/config.py` — 1 类 / 4 方法

- **L78 `Settings`** ← StrictModel

#### `src/universal_agent/app/product/profiles.py` — 2 类 / 2 方法

- **L26 `Profile`** ← object · 一个 Agent 实例的装配描述。
- **L81 `StaticSource`** ← ContextSource · 一段固定文本的 prompt 片段。

#### `src/universal_agent/app/product/runtime.py` — 3 类 / 24 方法

- **L103 `WorldGroup`** ← object · 一组可以整体开关的工具（手机 / 家居 / 以后的世界）。
- **L129 `Runtime`** ← object
- **L1094 `_RelayApprover`** ← object · 把子代理的审批请求转发到父会话。

### runtime


#### `src/universal_agent/agent/runtime/agent.py` — 5 类 / 28 方法

- **L104 `TurnResult`** ← StrictModel · 一个 turn 的结果快照。可序列化，直接给 API / CLI 用。
- **L117 `_StepBlocked`** ← Exception · `agent/pre-step` 拒绝本步进入。
- **L130 `AgentConfig`** ← object
- **L141 `AgentStatus`** ← StrEnum · Agent 现在在忙吗。
- **L163 `Agent`** ← object

#### `src/universal_agent/agent/runtime/agents_md.py` — 1 类 / 7 方法

- **L39 `AgentsMdSource`** ← ContextSource

#### `src/universal_agent/agent/runtime/compact.py` — 4 类 / 5 方法

- **L64 `CompactionError`** ← AgentError
- **L69 `CompactionPlan`** ← object · 一次压缩要做的事。`start_seq`/`end_seq` 是日志里的遮蔽区间（闭区间）。
- **L80 `CompactionResult`** ← object
- **L112 `Compactor`** ← object

#### `src/universal_agent/agent/runtime/context.py` — 2 类 / 4 方法

- **L119 `BuiltContext`** ← object · 一次装配的结果，以及"为了放得下丢了什么"。
- **L139 `ContextBuilder`** ← object

#### `src/universal_agent/agent/runtime/drift.py` — 2 类 / 6 方法

- **L43 `Drift`** ← object · 一次检测结果。`code` 是给日志/测试用的稳定标识，`text` 是给模型看的话。
- **L51 `DriftDetector`** ← object · 按步喂进工具结果，在阈值点上吐出一次提示。

#### `src/universal_agent/agent/runtime/events.py` — 11 类 / 0 方法

- **L30 `TurnStarted`** ← StrictModel
- **L35 `StepStarted`** ← StrictModel
- **L40 `ChunkEmitted`** ← StrictModel
- **L46 `AssistantEmitted`** ← StrictModel
- **L53 `ToolStarted`** ← StrictModel
- **L61 `ToolFinished`** ← StrictModel
- **L71 `TurnFinished`** ← StrictModel
- **L82 `Compacted`** ← StrictModel · 一次压缩完成。只广播，事实在 `compaction` 事件里。
- **L91 `DriftNoticed`** ← StrictModel · 检测到"在原地打转"，并已经把提醒塞进了下一步的 prompt。
- **L104 `NoticeRaised`** ← StrictModel · 一条命令的执行结果，或任何"不属于对话、但用户该看到"的一句话。
- **L116 `StepGate`** ← object · `agent/pre-step` 的载荷：一次 step **还没有进入**时的问询。

#### `src/universal_agent/agent/runtime/inbox.py` — 3 类 / 9 方法

- **L23 `InboxKind`** ← StrEnum
- **L29 `InboxItem`** ← object
- **L37 `SteeringInbox`** ← object

#### `src/universal_agent/agent/runtime/jobs.py` — 3 类 / 9 方法

- **L32 `JobState`** ← StrEnum
- **L44 `JobInfo`** ← StrictModel
- **L56 `JobManager`** ← object

#### `src/universal_agent/agent/runtime/prompt.py` — 4 类 / 4 方法

- **L46 `SourceBlock`** ← object · 一段外部注入内容（技能说明 / 记忆 / 连接器提示）。
- **L53 `ContextSource`** ← object · Prompt 的扩展点。
- **L81 `PromptContext`** ← object
- **L101 `PromptBuilder`** ← object

### session


#### `src/universal_agent/core/session/commands.py` — 2 类 / 1 方法

- **L37 `Command`** ← object · 一条**已识别**的命令。`args` 保留原样（含空格），由处理函数自己决定怎么解释。
- **L66 `CommandResult`** ← object · 执行结果。

#### `src/universal_agent/core/session/events.py` — 20 类 / 4 方法

- **L39 `SessionEventType`** ← StrEnum
- **L78 `SurfaceAppend`** ← StrictModel
- **L82 `SurfaceReplace`** ← StrictModel · 压缩不是删日志，是加一条遮蔽记录。被遮蔽的节点靠 `source_event_seqs` 追溯。
- **L93 `SessionEvent`** ← StrictModel
- **L160 `SessionCreatedData`** ← StrictModel
- **L167 `TurnStartData`** ← StrictModel
- **L174 `TurnEndReason`** ← StrEnum · 7 元闭集。禁止临时值：恢复逻辑要靠它穷举。
- **L186 `TurnEndData`** ← StrictModel
- **L193 `StepStartData`** ← StrictModel
- **L198 `StepEndData`** ← StrictModel
- **L204 `ToolCallData`** ← StrictModel
- **L212 `ToolStartData`** ← StrictModel · dispatch 已开始。有了它，"没启动"与"启动了但没结果"才能在恢复时区分。
- **L220 `ToolResultData`** ← StrictModel
- **L238 `ApprovalAskedData`** ← StrictModel · 审批请求已发出。没有它，"用户拒绝了"与"系统根本没问"在日志里分不出来。
- **L248 `ApprovalDecidedData`** ← StrictModel
- **L254 `LlmRetryData`** ← StrictModel
- **L263 `TodoUpdateData`** ← StrictModel · 一次计划的全量快照，不是增量。
- **L275 `GoalChangeData`** ← StrictModel · 一次目标变更。
- **L290 `CompactionData`** ← StrictModel · 一次上下文压缩：摘要消息 + 它遮蔽的区间。
- **L306 `ContextTrimmedData`** ← StrictModel · 一次预算裁剪：一句"更早的 N 组已省略" + 它遮蔽的区间。

#### `src/universal_agent/core/session/goal.py` — 1 类 / 3 方法

- **L47 `SessionGoalService`** ← object · 一个会话一个实例，和 `SessionLog` 同寿。

#### `src/universal_agent/core/session/log.py` — 1 类 / 30 方法

- **L62 `SessionLog`** ← object

#### `src/universal_agent/core/session/projection.py` — 1 类 / 5 方法

- **L27 `ProjectionRegistry`** ← object

#### `src/universal_agent/core/session/repair.py` — 1 类 / 0 方法

- **L42 `RepairAction`** ← object

#### `src/universal_agent/core/session/store.py` — 4 类 / 33 方法

- **L46 `SessionMeta`** ← StrictModel
- **L55 `SessionStore`** ← Protocol · 存储端口。`append` 只入内存缓冲，落盘由 `flush` 决定——批量写 + 检查点 fsync。
- **L77 `JsonlStore`** ← object
- **L254 `BlobStore`** ← object · 内容寻址存储。同一份内容只落一次盘，事件里只存 sha256 引用。

#### `src/universal_agent/core/session/surface.py` — 1 类 / 0 方法

- **L33 `SurfaceFold`** ← object

### tools


#### `src/universal_agent/agent/tools/builtin/files.py` — 6 类 / 0 方法

- **L34 `ReadFileArgs`** ← BaseModel
- **L40 `WriteFileArgs`** ← BaseModel
- **L45 `EditFileArgs`** ← BaseModel
- **L52 `ListDirArgs`** ← BaseModel
- **L56 `GlobArgs`** ← BaseModel
- **L61 `GrepArgs`** ← BaseModel

#### `src/universal_agent/agent/tools/builtin/goal.py` — 2 类 / 0 方法

- **L37 `UpdateGoalArgs`** ← BaseModel
- **L160 `_NoArgs`** ← BaseModel · `get_goal` 不需要参数；但 `args_model` 不能为空，否则 schema 里没有 type。

#### `src/universal_agent/agent/tools/builtin/shell.py` — 3 类 / 0 方法

- **L47 `ShellArgs`** ← BaseModel
- **L61 `ShellOutputArgs`** ← BaseModel
- **L74 `ShellKillArgs`** ← BaseModel

#### `src/universal_agent/agent/tools/builtin/task.py` — 3 类 / 0 方法

- **L34 `SubagentRequest`** ← object
- **L45 `SubagentResult`** ← object
- **L57 `TaskArgs`** ← BaseModel

#### `src/universal_agent/agent/tools/builtin/todo.py` — 1 类 / 0 方法

- **L32 `TodoWriteArgs`** ← BaseModel

#### `src/universal_agent/agent/tools/executor.py` — 3 类 / 17 方法

- **L56 `ToolRun`** ← StrictModel
- **L71 `_StageFailure`** ← Exception · 拦截链拒绝了这次调用。携带的是"最终该返回什么"，不是异常本身。
- **L80 `ToolExecutor`** ← object

#### `src/universal_agent/agent/tools/registry.py` — 2 类 / 10 方法

- **L23 `ToolNameError`** ← ValueError
- **L35 `ToolRegistry`** ← object

#### `src/universal_agent/agent/tools/spill.py` — 2 类 / 6 方法

- **L32 `SpillRef`** ← object · 落盘结果。`path` 是相对工作区根的路径，模型可以直接 `read_file`。
- **L40 `SpillStore`** ← object

#### `src/universal_agent/agent/tools/stages.py` — 2 类 / 0 方法

- **L33 `ToolCallStage`** ← object · `tools/pre-execute` 的载荷：一次即将执行的调用。
- **L48 `ToolResultStage`** ← object · `tools/post-execute` 的载荷：一次已经**执行完**的结果。

#### `src/universal_agent/agent/tools/types.py` — 7 类 / 5 方法

- **L29 `ActionStatus`** ← StrEnum · 一次动作的结局。五个值不是"错误分类"，而是**五种不同的下一步**。
- **L52 `ActionResult`** ← StrictModel · 动作结果的结构化形态。
- **L75 `ToolImage`** ← StrictModel · 工具要**给模型看**的一张图。
- **L91 `ToolOutcome`** ← StrictModel · 工具执行结果。
- **L117 `ToolContext`** ← object · 工具执行时能看到的运行时上下文。
- **L156 `ToolDefinition`** ← object
- **L206 `ToolError`** ← Exception · 工具内部抛出的可归因错误。`code` 必须是 `ErrorCode` 里的闭集成员。

### visual


#### `src/universal_agent/app/visual/charts.py` — 5 类 / 0 方法

- **L48 `BarItem`** ← BaseModel
- **L53 `BarArgs`** ← BaseModel
- **L59 `SeriesArgs`** ← BaseModel
- **L64 `LineArgs`** ← BaseModel
- **L70 `FlowArgs`** ← BaseModel

#### `src/universal_agent/app/visual/contract.py` — 2 类 / 3 方法

- **L47 `WidgetError`** ← ValueError · markup 不满足契约。调用方应把它变成工具的明确失败，而不是把内容发出去。
- **L51 `_Inspector`** ← HTMLParser

### worlds


#### `src/universal_agent/app/worlds/home/caps.py` — 5 类 / 6 方法

- **L44 `HomeStore`** ← Protocol · capability 层对世界的最低要求：六个语义动作 + 一次观察。
- **L69 `EmptyArgs`** ← BaseModel · 观察不需要参数。用空的 pydantic 模型而不是 `BaseModel` 本身：
- **L74 `TargetArgs`** ← BaseModel
- **L83 `BrightnessArgs`** ← TargetArgs
- **L87 `SceneArgs`** ← BaseModel

#### `src/universal_agent/app/worlds/home/ha.py` — 3 类 / 16 方法

- **L58 `HaUnavailable`** ← Exception · 连不上 HA（网络、超时、连接被拒）。与"HA 返回 4xx"是两件事。
- **L62 `HaRejected`** ← Exception
- **L69 `HaHomeStore`** ← object · `HomeStore` 的 Home Assistant 实现。

#### `src/universal_agent/app/worlds/home/mock.py` — 1 类 / 9 方法

- **L42 `MockHomeStore`** ← object

#### `src/universal_agent/app/worlds/home/model.py` — 5 类 / 3 方法

- **L25 `EntityType`** ← StrEnum · 实体的类别。它决定"能对它做什么"，而不是"它是谁"。
- **L33 `EntityState`** ← BaseModel · 实体的当前状态。
- **L58 `Entity`** ← BaseModel · World 里的一个具体对象。
- **L75 `HomeSnapshot`** ← BaseModel · 一次完整观察。
- **L92 `HomeError`** ← Exception · 世界层的可归因失败。

#### `src/universal_agent/app/worlds/home/mqtt.py` — 2 类 / 15 方法

- **L62 `_Slot`** ← object
- **L83 `MqttHomeStore`** ← object

#### `src/universal_agent/app/worlds/mobile/adb.py` — 1 类 / 35 方法

- **L190 `AdbMobileStore`** ← object · 一台通过 adb 连接的 Android 设备。

#### `src/universal_agent/app/worlds/mobile/attachments.py` — 1 类 / 7 方法

- **L42 `AttachmentStore`** ← object · 把截图存进工作区内的一个目录，并返回相对路径引用。

#### `src/universal_agent/app/worlds/mobile/attribution.py` — 1 类 / 0 方法

- **L41 `FailureKind`** ← enum.StrEnum · P6 的六类失败 + 一个如实兜底。

#### `src/universal_agent/app/worlds/mobile/caps.py` — 23 类 / 20 方法

- **L124 `MobileStore`** ← Protocol · capability 层对手机世界的最低要求：三个观察 + 五个动作。
- **L179 `NoArgs`** ← BaseModel · 只读工具不需要参数。空模型而不是 `BaseModel` 本身：后者生成的 schema 不能用。
- **L183 `TapArgs`** ← BaseModel · 点击目标：四路定位，**语义优先、坐标兜底**。
- **L235 `KeyArgs`** ← BaseModel · 系统按键。是枚举而不是 keycode：模型没有「输入任意键值」的通道。
- **L248 `TextArgs`** ← BaseModel · 往当前焦点控件输入文本。
- **L271 `SetTextArgs`** ← BaseModel · 把输入框的内容**替换**成指定文字（一步到位，不是追加）。
- **L305 `ListAppsArgs`** ← BaseModel · 列出设备上已安装的包名。
- **L319 `LaunchArgs`** ← BaseModel · 启动一个 App。
- **L362 `ObserveArgs`** ← BaseModel · 观察这一屏。
- **L386 `ScreenshotArgs`** ← BaseModel · 截图。`attach=True` 时图会跟着这次结果一起给模型看。
- **L398 `WaitArgs`** ← BaseModel · 等待界面就绪。**这是省预算的工具，不是兜底工具。**
- **L432 `_BatchStepBase`** ← BaseModel · 批次里的一步。`intent` 会原样出现在审批卡和结果里，便于一次看清整批。
- **L442 `BatchTapStep`** ← TapArgs,_BatchStepBase
- **L446 `BatchTypeStep`** ← TextArgs,_BatchStepBase
- **L450 `BatchKeyStep`** ← KeyArgs,_BatchStepBase
- **L454 `BatchWaitStep`** ← WaitArgs,_BatchStepBase
- **L464 `BatchArgs`** ← BaseModel · v1 批量：最多 5 步，只允许 tap/type/key/wait。
- **L478 `LocateArgs`** ← BaseModel · 按文字描述找一个控件的坐标（**只定位，不点击**）。
- **L492 `SwipeArgs`** ← BaseModel · 滑动手势。
- **L515 `WheelArgs`** ← BaseModel · 把一个滚轮拨到目标值。模型只说「哪个滚轮、拨成什么」，怎么滑由代码现场标定。
- **L558 `ScrollToArgs`** ← BaseModel · 滚动直到找到目标。模型只说「找什么」，滑几屏、滑多远由代码现场执行。
- **L604 `SwipePageArgs`** ← BaseModel · 按「页」滑动，坐标由代码算。
- **L627 `MobileOpenArgs`** ← BaseModel · deep link 直达。模型只说「门牌号」，跳转和校验由代码做。

#### `src/universal_agent/app/worlds/mobile/fake.py` — 2 类 / 35 方法

- **L169 `_FakeWheel`** ← object · 一张"纸糊的滚轮"：值在一张表里循环，拖动按**确定的格数**移动。
- **L214 `FakeMobileStore`** ← object · 实现 `MobileStore`，数据全在内存。

#### `src/universal_agent/app/worlds/mobile/model.py` — 16 类 / 8 方法

- **L29 `ConnectionKind`** ← StrEnum · 设备是怎么连上来的。
- **L41 `DeviceState`** ← StrEnum · `adb devices` 报告的状态。只有 `DEVICE` 才代表"能执行命令"。
- **L54 `DeviceInfo`** ← BaseModel · 一台手机的身份证 + 当前连接状况。
- **L110 `UiNode`** ← BaseModel · UI 树里的一个节点——只保留"模型看了有用"的部分。
- **L172 `ForegroundApp`** ← BaseModel · 前台是谁。Android 的"前台"永远是一个 Activity，不是一个 App 名。
- **L183 `ConnectedDevice`** ← BaseModel · `adb devices` 里的一台设备。
- **L197 `UiDump`** ← BaseModel · 一次 UI dump 的解析结果。
- **L231 `MobileSnapshot`** ← BaseModel · 一次完整的现场观察：设备 + 屏幕 + 前台 + 屏幕上的节点。
- **L269 `VisualObservation`** ← BaseModel · 视觉兜底补出来的界面描述。
- **L287 `ScreenshotRef`** ← BaseModel · 截图的**引用**，不是截图本身。
- **L474 `ContentMovement`** ← BaseModel · 内容位移的**测量结果**，只陈述事实，不判断成败。
- **L498 `SwipeDelivery`** ← BaseModel · `store.swipe()` 的返回：只说"送达到没到、内容停没停"，不说成败。
- **L512 `ActionSnapshot`** ← BaseModel · 写操作的输出：动作后的真实快照 + 验证结论。
- **L524 `SwipeSnapshot`** ← ActionSnapshot · 滑动的输出：在 `ActionSnapshot` 之上补两轴（M1 第二阶段）。
- **L542 `LocateResult`** ← BaseModel · 一次定位的结论：坐标 + 凭什么信它。
- **L569 `MobileError`** ← Exception · Mobile World 的可归因失败。

#### `src/universal_agent/app/worlds/mobile/sensitive.py` — 1 类 / 0 方法

- **L79 `SensitiveHit`** ← object · 一次命中。`evidence` 是给日志和前端看的机器串，其余两个是给人看的。

#### `src/universal_agent/app/worlds/mobile/verify.py` — 4 类 / 1 方法

- **L48 `Verdict`** ← BaseModel · 一次验证的结论。`evidence` 是给人和日志看的依据，`detail` 是给模型看的解释。
- **L584 `Shift`** ← BaseModel · 两次快照之间"同一批节点"的位移统计。`matched` 是可信度的唯一来源。
- **L592 `SwipeVerdict`** ← Verdict · 滑动判定 = 结论 + **测量结果**。
- **L711 `ValueChange`** ← BaseModel · 同一个控件、同一个位置，文字（或无障碍描述）变了。

#### `src/universal_agent/app/worlds/mobile/vision.py` — 3 类 / 7 方法

- **L390 `VisionLocator`** ← Protocol · capability 层对视觉定位器的最低要求。
- **L407 `VisionEnumerator`** ← Protocol · 可选能力：看一屏，列出上面有什么。
- **L438 `OpenAiVisionLocator`** ← object · 用 `llm/openai_compat.py` 发"图 + 指令"，自己写提示词与解析。

#### `src/universal_agent/app/worlds/music/model.py` — 3 类 / 2 方法

- **L16 `Track`** ← StrictModel · 一首可被定位的歌。
- **L42 `NowPlaying`** ← StrictModel · 此刻在放什么。
- **L61 `PlayTarget`** ← StrictModel · 一次"去播放"的结果。

#### `src/universal_agent/app/worlds/music/providers/fake.py` — 1 类 / 5 方法

- **L31 `FakeMusicProvider`** ← object

#### `src/universal_agent/app/worlds/music/providers/kugou.py` — 1 类 / 6 方法

- **L220 `KuGouProvider`** ← object · name 是 `kugou`：多个音乐 provider 并存时按能力选，不是按注册顺序选。

#### `src/universal_agent/app/worlds/music/seam.py` — 3 类 / 14 方法

- **L36 `MusicError`** ← Exception · 播放器层可归因的失败。`status` 直接决定工具回执里的 `ActionStatus`。
- **L46 `MusicProvider`** ← Protocol · 一个音乐 provider 声明自己支持哪些动作。
- **L71 `MusicSeam`** ← object · provider 注册表 + 统一调用入口。

#### `src/universal_agent/app/worlds/music/tools.py` — 3 类 / 0 方法

- **L29 `_NoArgs`** ← BaseModel · `now_playing` 不需要参数：它问的是"这台机器"，不是"哪个平台"。
- **L33 `SearchArgs`** ← BaseModel
- **L38 `PlayArgs`** ← BaseModel

#### `src/universal_agent/app/worlds/news/model.py` — 2 类 / 1 方法

- **L30 `NewsItem`** ← StrictModel · 一条要闻（可能已合并多家来源）。
- **L65 `NewsDigest`** ← StrictModel · 一次聚合的结果。

#### `src/universal_agent/app/worlds/news/providers/fake.py` — 1 类 / 1 方法

- **L24 `FakeNewsProvider`** ← object

#### `src/universal_agent/app/worlds/news/providers/rss.py` — 1 类 / 4 方法

- **L383 `RssNewsProvider`** ← object

#### `src/universal_agent/app/worlds/news/seam.py` — 3 类 / 12 方法

- **L32 `NewsError`** ← Exception · 聚合层可归因的失败。`status` 决定工具回执里的 `ActionStatus`。
- **L42 `NewsProvider`** ← Protocol
- **L56 `NewsSeam`** ← object

#### `src/universal_agent/app/worlds/news/tools.py` — 1 类 / 0 方法

- **L41 `WeeklyArgs`** ← BaseModel

#### `src/universal_agent/app/worlds/web/extract.py` — 2 类 / 6 方法

- **L38 `Extracted`** ← object
- **L43 `_TextCollector`** ← HTMLParser

#### `src/universal_agent/app/worlds/web/model.py` — 2 类 / 0 方法

- **L14 `WebPage`** ← StrictModel · 一次成功取得响应的抓取结果。
- **L32 `WebHit`** ← StrictModel · 一条搜索结果。W0 没有搜索 provider，先把形状定下来。

#### `src/universal_agent/app/worlds/web/providers/http.py` — 1 类 / 5 方法

- **L57 `HttpFetchProvider`** ← object · 按能力声明只支持 `fetch`，不装搜索。

#### `src/universal_agent/app/worlds/web/seam.py` — 3 类 / 13 方法

- **L28 `WebError`** ← Exception · 抓取层可归因的失败。`status` 直接决定工具回执里的 `ActionStatus`。
- **L38 `WebProvider`** ← Protocol · 一个 web provider 声明自己支持哪些动作。
- **L57 `WebSeam`** ← object · provider 注册表 + 统一调用入口。

#### `src/universal_agent/app/worlds/web/tools.py` — 2 类 / 0 方法

- **L31 `FetchArgs`** ← BaseModel
- **L39 `SearchArgs`** ← BaseModel