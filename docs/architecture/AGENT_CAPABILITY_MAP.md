# 智能体功能地图

> **一句话**：功能是竖着切的（一个功能穿过多个包），代码是横着切的（一个包装很多功能）。
> 这份文件让你**两个方向都能查**：竖查"这个功能在哪"，横查"这个包里有什么"。
>
> 与姐妹文档的分工：
> [`MAP.md`](MAP.md) 回答"文件 → 干什么"，[`../ARCHITECTURE.html`](../ARCHITECTURE.html) 回答
> "包 → 能做什么"。**本文回答"功能 → 穿过哪些包"**，这是前两者都没有的角度。
>
> 生成依据：`src/universal_agent/` 200 个 `.py`、约 2.92 万行的模块 docstring + AST 提取的类与函数，**不含推测**。
> 所有路径相对 `src/universal_agent/`，行号可跳转。

---

## 0. 先说清"为什么糊涂"

代码是**按职责分区**切的，但"一个智能体有哪些功能"是**按能力**切的。
这两把刀方向垂直：

```
              对话循环   上下文   工具执行   世界设备   产品入口
  agent/          ●         ●        ○         ○         ○
  extensions/     ○         ○        ●         ●         ○
  security/       ●         ○        ●         ○         ○
  platform/       ○         ○        ●         ○         ●
  interfaces/     ○         ○        ○         ○         ●
```

**"工具执行"这一个功能，在 `security` 判权限、在 `extensions/capabilities` 跑流水线、
在 `platform/infrastructure` 落副作用、在 `extensions/worlds` 定义设备能做什么**——
四块代码，横跨三个分区。

更绕的是：即使在同一分区里也不行。`agent/` 里同时住着最低层的 `agent/kernel`（RANK 0）
和第 6 层的 `agent/runtime`（RANK 6）。**分区回答"这属于谁的职责"，不回答"谁依赖谁"。**
所以你按目录翻，永远拼不出一件事的全貌。这不是你记不住，是切法不同。

**这份文件的用法**：

- 想知道"改某个功能要动哪些文件" → 看 **第 1 节（13 张功能卡）**，竖着查。
- 想知道"某个包里到底装了什么、该不该放这儿" → 看 **第 2 节（15 个坐标的内部区划）**，横着查。
- 想快速定位一个陌生的类 → 看 **第 3 节（功能域 × 坐标 速查表）**。
- 想知道"某个功能是不是还没有" → 看 **第 6 节（缺口清单）**。

> 这份文档跨过了三代目录：`core/ agent/ app/` 三层 → 11 个平行顶层包 → 现在的
> 5 个分区 / 15 个坐标。**路径与包名已全量对齐到第三代**（87 处引用逐条按真实文件校验过）；
> 第 1 节里"加东西改哪里"的**判断**跨代有效——它们说的是语义边界
> （比如"不要在 kernel 里加轮次概念"），不是目录名。

---

## 1. 十三张功能卡（竖查：这个功能在哪）

每张卡的格式：**它干什么 → 住哪（层/文件/类）→ 加东西改哪里 → 缺什么**。

---

### 卡 1　对话循环（一轮对话怎么跑完）

**干什么**：接收输入 → 组上下文 → 调模型 → 执行工具 → 判断是否结束 → 落盘。

| 坐标 | 位置 | 具体是什么 |
|---|---|---|
| `agent/runtime` | `agent/runtime/agent_loop/loop.py` | `Agent`（27 方法）、`AgentConfig`、`TurnResult`、`_drive`（主循环）、`_run_turn` |
| `agent/runtime` | `agent/runtime/agent_loop/drift.py` | `DriftDetector`：重复调用/停滞检测 |
| `agent/runtime` | `agent/runtime/agent/inbox.py` | `SteeringInbox`：turn/step 两级领取输入 |
| `agent/kernel` | `agent/kernel/types/cancel.py` | `CancelToken`、`Cancelled`（`BaseException`） |
| `agent/kernel` | `agent/kernel/types/ids.py` | `SessionId`、`new_session_id` |
| `agent/context` | `agent/context/session/log.py` | `SessionLog`：每步先落盘再执行 |
| `interfaces` | `interfaces/api/app.py` / `interfaces/cli/cli.py` | 触发一轮对话的入口 |

**加东西改哪里**：改循环语义只动 `agent/runtime/agent_loop/loop.py`。**不要**在 `kernel/` 里加"轮次"概念——kernel 不认识 turn。

**缺什么**：无 pause/resume；完成判定靠模型自报；无 turn 级超时。`agent/runtime/task/jobs.py` 的 `JobManager` 写好了但**全项目 0 调用**。

---

### 卡 2　输入与打断（人怎么插话）

**干什么**：三种输入通道 + 斜杠命令。

| 坐标 | 位置 | 具体是什么 |
|---|---|---|
| `agent/runtime` | `agent/runtime/agent/inbox.py` | `InboxKind`、`InboxItem`、`SteeringInbox`（`push`/`claim_turn`/`claim_step`） |
| `agent/context` | `agent/context/session/commands.py` | `Command`、`parse`、`run`：`/goal`、`/help`，**不经过模型** |
| `interfaces` | `interfaces/api/app.py` | `POST /sessions/{id}/messages`、`/stream`、`/steer`、`/inject`、`/cancel` |
| `interfaces` | `interfaces/cli/cli.py` | `ConsoleRenderer`、`ConsoleApprover` |

**三条通道的区别**（改之前必须知道）：`send` 排队等下一轮；`steer` 本轮立刻可见；`inject` **不落盘**，只这一次请求可见。

**加东西改哪里**：加一个新斜杠命令 = 改 `agent/context/session/commands.py` 的 `_KNOWN` 与 `run`，两处。

---

### 卡 3　上下文装配（模型这一轮看到什么）

**干什么**：把会话事实 + 注入源裁剪成能放下的消息列表，超了就压缩。

| 坐标 | 位置 | 具体是什么 |
|---|---|---|
| `agent/intelligence` | `agent/intelligence/prompting/prompt.py` | `PromptBuilder`、`ContextSource`（**扩展点**：`observe`/`contribute`/`filter_tools`）、`PromptContext` |
| `agent/context` | `agent/context/builder/builder.py` | `ContextBuilder`、`BuiltContext.trimmed`、`estimate_chars`（**字符**估算） |
| `agent/context` | `agent/context/builder/compact.py` | `Compactor`、`CompactionPlan`、`CompactionResult` |
| `agent/context` | `agent/context/builder/agents_md.py` | `AgentsMdSource`：`AGENTS.md`/`CLAUDE.md` → system |
| `agent/context` | `agent/context/memory/providers/store.py` | `MemorySource`：记忆注入 |
| `extensions/capabilities` | `extensions/capabilities/skills/skill.py` | `SkillSource`：技能激活与工具过滤 |
| `platform/bootstrap` | `agent/context/builder/profiles.py` | `StaticSource`：profile 声明的固定段落 |
| `agent/context` | `agent/context/session/surface.py` | `fold_surface_nodes`：事件流 → 消息序列 |
| `agent/intelligence` | `agent/intelligence/contracts/meter.py` | `TokenMeter`：**token** 估算（与 `estimate_chars` 不是一回事） |

**加一个上下文来源**：实现 `ContextSource`（3 个方法），在 `platform/bootstrap/application.py` 的 `build_agent` 里 append 进去。**不改 Agent 循环。**

**缺什么**：无"事前 token 估算"（只有字符估算 + usage 事后校正）。

---

### 卡 4　模型调用（怎么跟大模型说话）

**干什么**：多供应商注册 → 选模型 → 流式请求 → 折叠成消息 → 记账 → 重试。

| 坐标 | 位置 | 具体是什么 |
|---|---|---|
| `agent/intelligence` | `agent/intelligence/contracts/types.py` | `StrictModel`、`LlmRequest`、8 种消息、7 种流 chunk、`Usage`、`ToolSchema` |
| `agent/intelligence` | `agent/intelligence/contracts/adapter.py` | `LlmAdapter` Protocol（`stream`） |
| `agent/intelligence` | `agent/intelligence/providers/openai_compat.py` | `OpenAiCompatAdapter`、`OpenAiCompatConfig`：SSE 解析，含图片/思维链/工具调用 |
| `agent/intelligence` | `agent/intelligence/routing/registry.py` | `LlmRegistry`、`ModelSelection`、`CallSpec`、`from_env` |
| `agent/intelligence` | `agent/intelligence/routing/retry.py` | `stream_with_retry`、`RetryPolicy`：只在"一个 chunk 都没发出"时重试 |
| `agent/intelligence` | `agent/intelligence/contracts/fold.py` | `fold_chunks`：流 → `AssistantMessage` |
| `agent/intelligence` | `agent/intelligence/contracts/meter.py` | `TokenMeter`、`MeterSnapshot` |
| `platform/bootstrap` | `platform/bootstrap/application.py` | `_llm_env`、`reload_llm`、`usage_view`、`_remote_quota` |

**加一个模型供应商**：写一个类实现 `stream()`（1 个方法），在 `bootstrap/application.py::_llm_env` 注册。**`intelligence/models/` 不需要改**。
只有当协议不是 OpenAI 兼容时才需要动 `intelligence/models/`。

---

### 卡 5　工具执行（一次工具调用怎么走完）

**干什么**：查注册表 → 校验参数 → 改参钩子 → 判权限 → 问人 → 执行 → 验输出 → 落盘 → 归一化。

| 坐标 | 位置 | 具体是什么 |
|---|---|---|
| `extensions/capabilities` | `extensions/capabilities/tools/executor/executor.py` | `ToolExecutor`（16 方法）、`ToolRun`：**10 步流水线** |
| `extensions/capabilities` | `extensions/capabilities/tools/registry/registry.py` | `ToolRegistry`、`sanitize_tool_name`、`ToolNameError` |
| `extensions/capabilities` | `extensions/capabilities/contracts/types.py` | `ToolDefinition`、`ToolOutcome`、`ActionResult`、`ActionStatus`（5 态）、`ToolContext`、`ToolError` |
| `extensions/capabilities` | `extensions/capabilities/tools/executor/stages.py` | `ToolCallStage`、`ToolResultStage`、`EVENT_TOOL_PRE_*` |
| `extensions/capabilities` | `extensions/capabilities/tools/executor/spill.py` | `SpillStore`：超长结果落盘，只回定位符 |
| `security` | `security/policy/permission.py` | `Policy`、`Rule`、`DangerLevel`、`PermissionMode`、`Approver` |
| `platform/infrastructure` | `platform/infrastructure/execution/local.py` | `LocalExecution`、`Workspace`：文件/进程/glob，**副作用唯一出口** |
| `platform/infrastructure` | `platform/infrastructure/execution/handles.py` | `ExecHandle`、`ExecRegistry`：后台命令，超时≠杀掉 |
| `agent/context` | `agent/context/session/events.py` | `ApprovalAskedData`、`ApprovalDecidedData`、`ToolCallData` 等 |

**加一个拦截/改写**：挂 `ToolCallStage`（`EVENT_TOOL_PRE_EXECUTE`），**改完参数必须重新校验**。
**加一个权限规则**：改 `security/policy/permission.py` 的 `Rule`，或在装配时传入。

**缺口**：`error_code` 与 `retryable` 的映射分散；审批实现有三份（`api.py:ApprovalBroker`、`cli.py:ConsoleApprover`、`runtime.py:_RelayApprover`）。

---

### 卡 6　内置工具（不依赖外部世界的工具）

| 层 | 位置 | 提供什么 |
|---|---|---|
| `extensions/capabilities` | `extensions/capabilities/tools/definitions/__init__.py` | `build_default_tools`：总装配 |
| `extensions/capabilities` | `extensions/capabilities/tools/definitions/files.py` | `read_file`/`write_file`/`edit_file`/`list_dir`/`glob`/`grep` + 6 个 Args |
| `extensions/capabilities` | `extensions/capabilities/tools/definitions/shell.py` | `shell`/`shell_output`/`shell_kill`：唯一 EXEC 级能力 |
| `extensions/capabilities` | `extensions/capabilities/tools/definitions/goal.py` | `get_goal`/`update_goal` |
| `extensions/capabilities` | `extensions/capabilities/tools/definitions/todo.py` | `todo_write` |
| `extensions/capabilities` | `extensions/capabilities/tools/definitions/task.py` | `task`：子代理（`SubagentSpawner` 由装配层注入） |
| `agent/context` | `agent/context/memory/providers/store.py` | `build_memory_tools` |
| `extensions/capabilities` | `extensions/capabilities/skills/install.py` | `build_skill_tools` |
| `extensions/capabilities` | `extensions/capabilities/tools/definitions/visual/charts.py` | `build_visual_tools` |

**统一契约**：13 个 `build_*_tools()` **全部返回 `list[ToolDefinition]`**。这是项目里已有的事实契约，加工具照它写。

---

### 卡 7　会话事实（发生过什么）

**干什么**：append-only 事件流，是"模型看到什么"的唯一事实来源。

| 坐标 | 位置 | 具体是什么 |
|---|---|---|
| `agent/context` | `agent/context/session/events.py` | `SessionEvent` 信封、`SessionEventType` 闭集、20 个 `*Data` 载荷 |
| `agent/context` | `agent/context/session/log.py` | `SessionLog`（30 方法）：**唯一写入口** |
| `agent/context` | `agent/context/session/store.py` | `SessionStore` Protocol、`JsonlStore`、`BlobStore`、`SessionMeta` |
| `agent/context` | `agent/context/session/projection.py` | `ProjectionRegistry`、`latest_todos` 等只读派生 |
| `agent/context` | `agent/context/session/repair.py` | 断裂会话修复 |
| `agent/context` | `agent/context/session/goal.py` | `SessionGoalService`：从事件折出当前目标 |
| `platform/infrastructure` | `platform/infrastructure/observability/metrics.py` | `SessionMetrics.from_events`：从事实派生指标 |
| `agent/context` | `agent/context/session/export.py` | markdown / json 导出 |
| `platform/infrastructure` | `platform/infrastructure/observability/summary.py` | `tool_summary`：工具调用 → 一行人读摘要 |

**铁律**：任何地方都**不允许**绕过 `SessionLog.append` 直接写文件。

**缺什么**：外部事件（定时器、外部系统主动推）不落盘；`SessionStore` 只有 `JsonlStore` 一个实现且构造被硬编码。

---

### 卡 8　记忆（跨会话的长期笔记）

| 坐标 | 位置 | 具体是什么 |
|---|---|---|
| `agent/context` | `agent/context/memory/providers/store.py` | `MemoryRecord`、`MemoryStore`（`remember`/`all`/`recent`/`search`）、`tokenize`、`MemorySource` |
| `agent/context` | `agent/context/session/log.py` | 记忆**不在**这里——记忆是独立 JSONL，不是会话事件 |

**机制**：JSONL 追加 + 词重叠打分（`overlap / sqrt(len(terms))`）。**无 embedding**。

**缺什么**：**没有 update / delete**（只能追加）。这是已知缺口 G5——记忆只能越写越多，写错了改不掉。

---

### 卡 9　扩展（不碰 Agent 核心就能加能力）

| 层 | 位置 | 提供什么 |
|---|---|---|
| `extensions/integrations` | `extensions/integrations/mcp/client.py` | `McpStdioClient`（JSON-RPC over stdio）、`McpServerSpec`、`load_mcp_server` |
| `extensions/capabilities` | `extensions/capabilities/skills/skill.py` | `Skill`、`SkillRegistry`、`SkillSource`：目录扫描 + frontmatter + 热加载 |
| `extensions/capabilities` | `extensions/capabilities/skills/install.py` | `build_skill_tools`：让模型自己装技能 |
| `extensions/integrations` | `extensions/integrations/external_apis/connector.py` | `HttpConnector`、`ConnectorSpec`：HTTP 服务 → 工具包 |
| `platform/bootstrap` | `platform/bootstrap/application.py` | `_load_connectors`、`_load_mcp_servers`：声明文件 → 实例 |

**加一个 MCP 服务**：改 `mcp_servers.json` 声明文件，**零代码**。
**加一个 Skill**：往 `skills/` 目录放 `SKILL.md`，**零代码**。

---

### 卡 10　世界与设备（能操作的外部系统）

| 坐标 | 位置 | 具体是什么 |
|---|---|---|
| `extensions/worlds` | `worlds/home/` | 家居：`HomeStore` Protocol（6 动作）+ mock/mqtt/ha 三实现 + 6 capability |
| `extensions/worlds` | `worlds/mobile/` | 手机：`MobileStore` Protocol（16 动作）+ adb 实现 + 判定树 + 假手机 + 视觉定位，**9,071 行** |
| `extensions/worlds` | `worlds/music/` | 音乐：`MusicSeam` + `MusicProvider` + 酷狗/假实现 + 3 capability |
| `extensions/worlds` | `worlds/news/` | 新闻：`NewsSeam` + RSS 聚合 + 1 capability |
| `extensions/worlds` | `worlds/web/` | 网页：`WebSeam` + httpx 抓取 + 2 capability |
| app | `app/worlds/computer/` | **空壳，9 行** |
| `extensions/capabilities` | `extensions/capabilities/contracts/types.py` | `ActionResult`/`ActionStatus`：世界回报结果的公共契约 |
| `security` | `security/policy/permission.py` | `DangerLevel`：世界声明自己多危险 |

**世界的"六件套"模板**（home 是最干净的一份，照它写）：

```
model.py      数据模型（Entity/Snapshot）
caps.py       Store Protocol + capability 定义（build_*_tools）
<impl>.py     真实实现（mqtt.py / adb.py / kugou.py）
providers/    可插拔实现（music/news/web 用这个形状）
fake.py       内存假实现（离线验证失败分支）
__init__.py   只导出，不写逻辑
```

**新加一个世界**：6 个文件 + 在 `bootstrap/application.py::create` 里加一段装配（**这是当前唯一需要改装配层的地方**）。

---

### 卡 11　视觉呈现（只给人看，不进模型上下文）

| 坐标 | 位置 | 具体是什么 |
|---|---|---|
| `extensions/capabilities` | `extensions/capabilities/tools/definitions/visual/charts.py` | `build_visual_tools`、`BarArgs`/`LineArgs`/`FlowArgs`：4 个图表能力 |
| `extensions/capabilities` | `extensions/capabilities/tools/definitions/visual/contract.py` | `WidgetError`、`_Inspector`：SVG/HTML 白名单校验 |
| `agent/intelligence` | `agent/intelligence/contracts/types.py` | `WidgetBlock`：图表在消息里的载体 |

**边界**：图表**不进模型上下文**，只进用户界面。所以它属于 `capabilities/tools/definitions/visual/`，不属于模型上下文。

---

### 卡 12　产品入口与装配（怎么把零件拼起来）

| 坐标 | 位置 | 具体是什么 |
|---|---|---|
| `platform/bootstrap` | `platform/bootstrap/application.py` | `Runtime`（21 方法）、`WorldGroup`、`Runtime.create`（**335 行装配**）、`build_agent`、`_turn_deps`、`_make_spawner` |
| `interfaces` | `interfaces/api/app.py` | `create_app`（676 行、30 路由）、`AppState`、`ApprovalBroker`、9 个请求模型 |
| `interfaces` | `interfaces/cli/cli.py` | typer 命令 + `ConsoleRenderer` + `ConsoleApprover` |
| `interfaces` | `interfaces/desktop/desktop.py` | pywebview 壳，662 行 / 25 个顶层函数 |
| `platform/infrastructure` | `platform/configuration/config.py` | `Settings`（**55 字段**）、`load_dotenv`、`update_env_file` |
| `platform/bootstrap` | `agent/context/builder/profiles.py` | `Profile`、`StaticSource`、`resolve`、`select` |
| __root__ | `__main__.py` | `python -m universal_agent` |

**装配层的特权**：它是**唯一**允许 import 全部三层的文件。所以"把某个能力接进来"的代码写在这里是对的，不是耦合。

**当前痛点**：`Runtime.create` 335 行里塞了 6 个世界的 if/elif，加世界就要改它。这是第 4 节"加世界"流程里唯一不优雅的一步。

---

### 卡 13　可观测（出事时怎么查）

| 坐标 | 位置 | 具体是什么 |
|---|---|---|
| `platform/infrastructure` | `platform/infrastructure/logging/logging.py` | `JsonFormatter`、`HumanFormatter`、`setup_logging`（幂等） |
| `platform/infrastructure` | `platform/infrastructure/observability/metrics.py` | `SessionMetrics.from_events`：**纯函数**，可对历史会话重算 |
| `agent/runtime` | `agent/runtime/state/events.py` | `EVENT_*` 11 个：推给 UI 的广播事件 |
| `platform/infrastructure` | `platform/infrastructure/observability/summary.py` | 工具调用 → 人读摘要 |
| `interfaces` | `interfaces/api/app.py` | `/sessions/{id}/status`、`/stream`（SSE） |

**两种事件别混**（这是最容易搞错的一处）：

- **事实事件** `agent/context/session/events.py`：append-only 落盘，**唯一事实**。
- **广播事件** `kernel/events/bus.py::TypedEventBus`：可丢，给 UI 和拦截链用，三档派发 `emit`/`serial`/`waterfall`。

---

## 2. 十五个坐标的内部区划（横查：这个坐标放了什么）

规模是 200 个 `.py`、约 2.92 万行。**每个坐标只回答一个问题**，这就是它不糊涂的原因。

| 坐标 | 行数 | 内部怎么分 | 这个坐标回答的问题 | 不该放什么 |
|---|---|---|---|---|
| `agent/kernel` | 774 | `types/`（原语）· `contracts/`（Goal/Todo 契约）· `events/`（总线）· `exceptions/`（错误族） | "最底下的那些词是什么" | 任何业务概念、任何 IO |
| `agent/intelligence` | 1,556 | `contracts/`（types · adapter · fold · meter）· `providers/` · `routing/` · `prompting/` · `reasoning/` · `planning/` | "怎么跟模型说话" | 会话、工具、世界 |
| `security`（整区） | 176 | `policy/` 单点有实现；`approval` `audit` `authorization` `sandbox` `identity` `contracts` 六个是预留位 | "这一步能不能做" | 具体工具名、具体世界 |
| `platform/infrastructure` | 1,060 | `execution/`（协议 + 本地实现 + 进程 + 输出）· `logging/` · `observability/` · `storage/` · `database/` · `messaging/` · `scheduler/` | "副作用和日志从哪出去" | 是哪个工具在调用 |
| `platform/configuration` | 473 | `config.py` + 校验 | "配置从哪来、默认值是多少" | 业务默认值 |
| `platform/services` | 169 | `registry/` · `resolver/` · `context/` | "谁把服务交给谁" | 业务逻辑 |
| `platform/events` | 8 | 只有 `__init__.py`：声明"事件分发归这里" | "事件往后怎么走" | 目前为空——总线在 `agent/kernel/events/` |
| `platform/plugins` | 7 | `discovery/` `lifecycle/` `loader/` `manifest/` `registry/` `resolver/`，全部是预留位 | "插件怎么被发现与装载" | 目前为空 |
| `extensions/capabilities` | 3,081 | `contracts/`（工具契约）· `tools/`（`definitions/` 内置工具 · `registry/` · `executor/`）· `skills/` · `workflows/`（预留） | "模型手上有什么" | 具体世界的业务逻辑 |
| `extensions/worlds` | 13,352 | 六个世界各一个子包（`mobile/` `home/` `music/` `news/` `web/` `computer/`）+ `contracts/` 预留位 | "能操作的外部系统长什么样" | 世界之间互相 import |
| `extensions/integrations` | 849 | `mcp/` · `external_apis/`（Connector）· `device_protocols/` · `contracts/` | "外部系统怎么接进来" | 被上层反向 import |
| `agent/context` | 2,782 | `session/`（事实）· `builder/`（装配）· `memory/`（长期笔记）· `knowledge/` `retrieval/` `user_context/` `contracts/` | "发生过什么、这一轮看到什么" | Agent 怎么跑、工具怎么执行 |
| `agent/runtime` | 1,571 | `agent_loop/`（loop · drift）· `agent/`（inbox）· `task/`（jobs）· `state/`（事件）· `execution/` · `planning/` · `orchestration/` | "一个 turn 怎么跑完" | 产品、入口、具体设备 |
| `interfaces`（整区） | 2,028 | `cli/` · `api/` · `desktop/`，另有 `voice/` `device_gateway/` `notifications/` 三个预留位 | "人怎么进来" | 业务逻辑（只做翻译与转发） |
| `platform/bootstrap` | 1,294 | `application.py`（`Runtime.create`）+ profile 装配 | "零件怎么拼成一个产品" | 业务能力本身 |

> **`extensions/worlds` 占 46% 的行数，这是投入倾斜不是结构问题。** `mobile` 一家就 9,000+ 行——
> 一台安卓手机的 adb / 控件树 / 动作验证 / 视觉定位本来就有这么多，而且它内部
> （`resources/` / `services/` / `providers/`）已经按"看不看得见 / 能做什么 / 怎么送达"分开了。

> **判定"该不该放在这个坐标"的四条**：① 它的名字里有没有本坐标不该有的业务词
> ② 它要不要 IO（`agent/kernel` 一律不要）③ 它是否只被依赖、不依赖同层
> ④ 删掉它之后，是不是至少两个包编不过（是 → 位置合理）。

> **只有 `__init__.py` 的子包不进架构图。** `agent/context/knowledge/`、
> `platform/events/`、`platform/plugins/` 这些是"先说好位置、再等人来写"的预留位，
> 画进 `ARCHITECTURE.html` 只会得到一排空卡片。口径在
> `tests/architecture/test_arch_diagram.py::real_packages()`。

---

## 3. 功能域 × 坐标 速查表

横着读一行 = 这个功能散在哪些坐标；竖着读一列 = 这个坐标服务了哪些功能。
**加粗** = 主战场。

| 功能域 | 主战场 | 还牵涉 |
|---|---|---|
| 1 对话循环 | **`agent/runtime`** `agent_loop/loop.py` | `agent/kernel`（cancel / ids）· `agent/context`（session/log）· `interfaces`（触发） |
| 2 输入与打断 | **`agent/runtime`** `agent/inbox.py` | `agent/context`（session/commands）· `interfaces`（api / cli 路由） |
| 3 上下文装配 | **`agent/context`** `builder/` | `agent/intelligence`（prompting / meter）· `agent/context`（memory）· `extensions/capabilities`（skills）· `platform/bootstrap`（profiles） |
| 4 模型调用 | **`agent/intelligence`** `contracts/` + `providers/` | `agent/kernel`（错误 / 事件）· `platform/bootstrap`（装配与注册） |
| 5 工具执行 | **`extensions/capabilities`** `tools/executor/` | `security`（policy）· `platform/infrastructure`（execution）· `agent/kernel`（events） |
| 6 内置工具 | **`extensions/capabilities`** `tools/definitions/` | `platform/infrastructure`（execution）· `agent/context`（memory）· `extensions/capabilities`（skills / visual） |
| 7 会话事实 | **`agent/context`** `session/` | `agent/kernel`（ids / cancel）· `platform/infrastructure`（observability 从它派生指标） |
| 8 记忆 | **`agent/context`** `memory/` | `extensions/capabilities`（`contracts/types.py` 的 ToolContext） |
| 9 扩展 | **`extensions/integrations`** + **`extensions/capabilities/skills`** | `security`（权限）· `platform/bootstrap`（装载） |
| 10 世界与设备 | **`extensions/worlds`** | `extensions/capabilities`（工具契约）· `security`（DangerLevel）· `agent/intelligence`（模型类型） |
| 11 视觉呈现 | **`extensions/capabilities`** `tools/definitions/visual/` | `agent/intelligence`（WidgetBlock 契约）· `interfaces`（渲染） |
| 12 产品入口与装配 | **`platform/bootstrap`** + **`interfaces`** | 所有坐标 |
| 13 可观测 | **`platform/infrastructure`** `observability/` | `agent/context`（session 事实）· `agent/runtime`（state 事件）· `interfaces`（SSE 推送） |

**读法**：一个功能横跨 3~5 个坐标是正常的——这正是"按依赖切"和"按能力切"两把刀的结果。
想知道具体哪个文件，去第 1 节对应那张卡。

---

## 4. 四个"我要加 X"的定位流程

### 4.1 加一个设备能力（比如智能窗帘）

```
1. 数据模型      worlds/home/model.py          加 Curtain 相关字段（或复用 Entity）
2. 契约          worlds/home/caps.py           HomeStore 加 open/close/set_position
3. capability    worlds/home/caps.py           build_home_tools 里加 3 个 ToolDefinition
4. 实现          worlds/home/{mock,mqtt,ha}.py     各实现这 3 个方法
5. 权限          tools 定义里标 DangerLevel.WRITE
6. 验证          worlds/home/caps.py 里动作后 observe() 比对状态
7. 测试          tests/test_mock_world.py 加用例
改装配层？       不用。build_home_tools 已被调用，新工具自动进组
```

### 4.2 加一个手机操作能力

```
1. 参数模型      worlds/mobile/actions/caps.py         XxxArgs(BaseModel)
2. Store 方法    worlds/mobile/actions/caps.py         MobileStore Protocol 加一个方法
3. 真机实现      worlds/mobile/runtime/adb.py          AdbMobileStore 实现（唯一碰 subprocess 处）
4. 判定          worlds/mobile/actions/verify.py       verify_xxx() → Verdict
5. capability    worlds/mobile/actions/caps.py         build_mobile_tools 里注册（注意：这个函数 1,880 行）
6. 假实现        worlds/mobile/runtime/fake.py         让离线测试能覆盖失败分支
7. 测试          tests/test_mobile_*.py
```

### 4.3 加一个 MCP 服务

```
只改声明文件：mcp_servers.json
零代码。bootstrap/application.py::_load_mcp_servers 已经处理。
```

### 4.4 加一个模型供应商

```
1. 适配器        intelligence/models/providers/<name>.py    实现 stream()（1 个方法）
   —— 如果协议是 OpenAI 兼容，直接复用 openai_compat.py，不写新文件
2. 注册          bootstrap/application.py::_llm_env  加一个 provider 分支
3. 测试          tests/test_openai_compat.py 照抄改
```

### 4.5 加一个全新世界

```
1. 一个子包      worlds/<name>/{__init__,model,seam,tools,fake}.py + providers/
2. 装配          bootstrap/application.py::create    加一段（这是唯一要改装配层的地方）
3. 开关          WorldGroup(name=..., label=..., detail=..., definitions=...)
4. 测试          tests/test_<name>.py + tests/test_worlds.py
```

---

## 5. 三步检索法（找不到东西时）

1. **先问"这是几号功能"** → 回第 1 节对号，看那张卡里哪一层有它。
2. **用类名搜，不要用目录猜**：`Grep "class XxxStore" src/` 比翻目录快，因为类的名字基本都带职责后缀（`Store`/`Seam`/`Registry`/`Executor`/`Source`/`Builder`/`Provider`）。
3. **看 `__init__.py` 的 `__all__`**：每个包的对外可见面都列在那里，是它自己的目录说明书。

---

## 6. 缺口清单（"这个功能有吗"）

| 功能 | 状态 | 证据 |
|---|---|---|
| Knowledge（知识库 / RAG / 向量检索） | **只有位置** | `agent/context/knowledge/` 只有 `__init__.py`，0 行实现 |
| Workflow（工作流 / DAG 编排） | **只有位置** | `extensions/capabilities/workflows/` 只有 `__init__.py`，0 行实现 |
| Scheduler（定时 / 延迟任务） | **只有位置** | `platform/infrastructure/scheduler/` 只有 `__init__.py`；`JobManager` 是后台任务且未接线 |
| Computer World | **空壳** | `extensions/worlds/computer/__init__.py` 9 行，只有注释 |
| 记忆的更新 / 删除 | **没有** | `MemoryStore` 只有 `remember`，无 `update`/`delete` |
| 后台任务（JobManager） | **写好了但没接** | `agent/runtime/task/jobs.py`，src 内 0 调用 |
| 依赖注入容器 | **写好了但没接** | `platform/services/registry/container.py::ServiceContainer`，生产 0 使用 |
| 暂停 / 恢复（pause/resume） | **没有** | 只有取消，无暂停 |
| 跨世界编排 | **没有** | 世界之间互不感知 |
| 事前 token 估算 | **没有** | 只有字符估算 + usage 事后校正 |

> 这 10 条是"你不知道有没有"的部分。**1-4 只有目录没有实现，5-7 是写了一半，8-10 是架构上缺**。
>
> 「只有位置」比「不存在」好一点：新增能力时不用再争论放哪个包，但**别把占位当成已实现**——
> 它们是 `__init__.py` 里的一段说明，`import` 得进来，什么也做不了。

---

## 附：一句话记住五个分区

| 分区 | 一句话 | 判断标准 |
|---|---|---|
| `agent/` | 不知道"产品"存在，也不知道"具体设备" | 出现"HTTP / CLI / 桌面 / 某个牌子的设备" → 放错了 |
| `extensions/` | 可以整块拔掉，本体只看得见它的契约 | 出现"loop / turn / 会话装配" → 放错了（世界不该知道 Agent 怎么跑） |
| `security/` | 只回答"这一步能不能做" | 出现具体工具名、具体世界名 → 放错了 |
| `platform/` | 不认识"智能体"这个概念 | 出现"模型 / 工具 / 会话"这三个词 → 放错了 |
| `interfaces/` | 只做翻译与转发，不算业务 | 出现业务规则 → 放错了 |

**记不住就问一句**：把这块代码删掉，是"智能体变笨了"还是"某个产品用不了了"？
前者归 `agent`，后者归 `extensions` 或 `interfaces`；都不是，那它大概属于 `platform`。
