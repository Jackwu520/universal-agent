# 开发者学习路线（按运行流程，不按目录）

> 快照 2026-12-11。这份路线**不按目录机械排序**，而是跟着一次任务走：
> 先看它从哪进来、怎么跑，再往里看基础设施，最后看世界与装配细节。
> 配套：本目录的 `CLASS_CATALOG.md` / `FUNCTION_CATALOG.md` /
> `DEPENDENCY_GRAPH.md` / `AGENT_EXECUTION_FLOW.md`。
>
> 预计投入：核心八关走完约需读完 20 个文件；不要试图一次读完全部 124 个 Python 文件。

---

## 第 0 关：先建立一张地图（30 分钟）

**目标**：知道三层分组和"什么不属于 Agent 核心"。

- **必读**：`docs/MAP.md`（已有，本路线不重复它）、`tests/test_layering.py:24-102`。
- **重点理解**：
  - `core → agent → app` 单向依赖；
  - `runtime` 不许 import `extensions/memory/product`；
  - `worlds` 不许 import `runtime/session/product`，也不许跨 world。
- **如何验证**：能回答"为什么 `SessionLog` 在 `core` 而不在 `app`？"
  和"能不能在 `home/caps.py` 里 `import agent.runtime.agent`？"（答案：不能，测试会红）

---

## 第 1 关：Product 如何启动和装配 Agent

**目标**：看懂 `Runtime.create()` 这一大段到底装了什么。

- **必读文件**：`app/product/runtime.py`（先看文件头 1-25 行、`:129-190`、`:181-490`、
  `:792-860`）。
- **重点类**：`Runtime`（`:129`）、`WorldGroup`（`:103`）。
- **重点方法**：`Runtime.create():181` → `Runtime.agent()/build_agent():792/807`。
- **看完应理解**：Agent 在启动阶段**不存在**，每次会话才造；
  `ToolExecutor` 与 `Agent` 共用同一个 `bus`（这是 waterfall 能生效的前提）。
- **如何验证**：在 `create()` 里数出"哪几行是在装 world"，并说明为什么
  MQTT 连不上要启动失败而不是降级 mock。

---

## 第 2 关：Agent Runtime 怎么跑一个 turn

**目标**：把主循环刻进脑子。

- **必读文件**：`agent/runtime/agent.py`（只看 `:312-560` 与 `:700-750`、`:832-890`）。
- **重点类**：`Agent`（`:163`）、`AgentStatus`（`:141`）、`_StepBlocked`。
- **重点方法**：`run_turn():312` → `_run_turn():331` → `_drive():514` →
  `_enter_step():475` → `_messages():832` → `_run_tools():700`。
- **看完应理解**：
  - 一个 turn 可以有**零个 step**（pre-step 拒绝时）；
  - 四条不变量里"先落盘再执行"落在 `_run_tools()` 的前三行；
  - system 是**从日志来的**，不是临时拼的。
- **如何验证**：读 `tests/test_agent_loop.py::test_plain_text_turn_event_sequence`
  与 `test_system_prompt_is_admitted_once_per_session`，能解释事件顺序。

---

## 第 3 关：LLM 层怎么工作

**目标**：理解"流是一等公民，消息是折叠结果"。

- **必读文件**：`core/llm/types.py`、`fold.py`、`retry.py`、`registry.py:73-100`、
  `openai_compat.py`。
- **重点类**：`LlmRegistry`（`registry.py:37`）、`CallSpec`（`:30`）。
- **重点方法**：`build_request():91`、`stream_with_retry()`、`fold_chunks()`。
- **看完应理解**：7 种 chunk → `AssistantMessage`；usage 必须先于 finish；
  重试落 `llm/retry` 事件；session_id 必带否则网关 400。
- **如何验证**：读 `tests/fakes/fake_llm.py` 的 `text_stream()` / `tool_stream()`，
  能说清它为什么必须与真适配器同构。

---

## 第 4 关：Tools 怎么注册、怎么执行

**目标**：搞清"Agent 不认识设备"是怎么做到的。

- **必读文件**：`agent/tools/types.py`（`:91-212`）、`registry.py`、`executor.py:131-190`。
- **重点类**：`ToolDefinition`（`types.py:156`）、`ToolOutcome`（`:91`）、
  `ToolRegistry`（`registry.py:35`）、`ToolExecutor`（`executor.py:80`）。
- **重点方法**：`ToolDefinition.schema():188`、`ToolRegistry.schemas()`、
  `ToolExecutor.run():131`、`_pre_execute():199`、`_post_execute():264`。
- **看完应理解**：工具是 **name + 描述 + 参数模型 + 危险等级**的四元绑定；
  handler 是捕获了具体 store 的闭包，靠 `registry.extend()` 动态注册；
  policy 用**改写后**的参数判定。
- **如何验证**：在 `Runtime.create()` 里找到 `build_home_tools(store)` 的注册点，
  再沿着 `ToolExecutor.run()` 走到 `handler()`——全程不需要 `import app.worlds`。

---

## 第 5 关：Policy 在哪约束操作

**目标**：知道"唯一判定出口"在哪，以及失败如何回传。

- **必读文件**：`core/policy/permission.py`（`:51-130`）、
  `agent/tools/executor.py:131-190`、`:329-390`。
- **重点类**：`Policy`（`:108`）、`Decision`（`:51`）、`ApprovalRequest`（`:88`）。
- **重点方法**：`Policy.check()`、`ToolExecutor._ask()`。
- **看完应理解**：allow/deny/ask 三态；无 approver 时 ask 按拒绝；
  授权记忆按 turn 清空（`executor.begin_turn()`）。
- **如何验证**：读 `tests/test_product.py::test_denied_approval_blocks_write`，
  说明为什么被拒后文件确实没写。

---

## 第 6 关：Session 怎么保存运行事实

**目标**：理解"日志是唯一事实"这个不变量。

- **必读文件**：`core/session/events.py`、`log.py:62-220`、`surface.py:42-137`、
  `projection.py:27-67`。
- **重点类**：`SessionLog`（`log.py:62`）、`JsonlStore`（`store.py:77`）、
  `ProjectionRegistry`（`projection.py:27`）。
- **重点方法**：`SessionLog.append():134`、`flush():155`、
  `fold_surface_nodes():42`、`ProjectionRegistry.compute():37`。
- **看完应理解**：压缩/裁剪**不删日志**，只追加 `SurfaceReplace`；
  投影是派生的，可重算；外部事件目前**不落盘**（`inbox.py`）。
- **如何验证**：读 `tests/test_compaction.py` 的 `assert_no_silent_loss()`，
  能解释"从视野消失的每个 seq 必须有事件解释"。

---

## 第 7 关：World 怎么连接外部系统

**目标**：看懂一个具体世界，不要平均用力。

- **必读文件**：`app/worlds/home/caps.py:44-233`（HomeStore Protocol + `act()`）、
  `home/mock.py`（最简实现）；有余力再看 `mobile/caps.py:124` 与 `verify.py`。
- **重点类**：`HomeStore`（Protocol，`:44`）、`MqttHomeStore`、`ActionResult`。
- **重点方法**：`home/caps.py::act():192`、`build_home_tools():184`。
- **看完应理解**：World 只说"能做什么"，不说"怎么做到"；
  验证在执行后做（`MISMATCH` / `UNREACHABLE`）；Home 与 Mobile 的 Protocol
  **故意不同**（同步观察 vs 现场抓取），不要统一。
- **如何验证**：读 `tests/test_mock_world.py::test_same_agent_loop_runs_a_home_task`，
  说明一次开灯走过了哪些文件。

---

## 第 8 关：如何增加新能力

**目标**：知道改哪里、不改哪里。

### 增加一个 Tool

1. 在合适的 world 的 `caps.py` 里加 `ToolDefinition`（签名 + danger + output_model）；
2. 若是新 world，先定义 Protocol + fake provider；
3. 在 `Runtime.create()` 里注册（`tools.extend(...)` 或 `WorldGroup`）；
4. 测试四类：正常 / 单点失败 / 全失败 fail-closed / 无 provider 不注册。
- **不要改**：`Agent`、`ToolExecutor`、`tool/schema` 协议。

### 增加一个 ContextSource（技能 / 记忆 / 项目约定）

1. 继承 `ContextSource`（`prompt.py:53`），实现 `observe()` / `contribute()`；
2. 在 `runtime.py` 的 `sources=[...]` 里插入，注意顺序；
3. 需要收窄工具时才实现 `filter_tools()`（只允许取交集）。
- **不要改**：`PromptBuilder`。

### 接一个新的外部事件

1. **当前缺口**：先补 `external/event` 落盘（见 `AGENT_EXECUTION_FLOW.md` §4）；
2. 走 `Agent.inject()`（不唤醒）或 `send()`（唤醒）；
3. 不要直接往 `_inbox._step` deque 塞东西——那会绕过事实层。

### 加一个 waterfall handler

1. `bus.on("tools/pre-execute", handler)`；handler 返回新的 `ToolCallStage` 或抛异常；
2. 改写参数后**必须仍通过 pydantic 校验**；
3. 不要在 post-execute 里把已发生的副作用报成失败。
- **现状**：三个 stage 已接调用点，但**生产代码里没有 handler**（只有测试）。

---

## 收尾：检验你是否真的懂了

按顺序回答这 10 个问题，卡住就回到对应关卡：

1. 为什么 `Runtime.create()` 里 MQTT 连不上要让启动失败？（第 1 关）
2. 一个 turn 的 `steps=0` 可能吗？什么时候？（第 2 关）
3. `fold_chunks()` 收到 usage 在 finish 之后会怎样？（第 3 关）
4. Agent 怎么知道有 `home_light_turn_on` 这个工具？它 import 了 home 吗？（第 4 关）
5. pre-execute 把 path 改写后，Policy 判定的是哪个 path？（第 5 关）
6. 压缩之后旧消息还在吗？重放时模型为什么看不到？（第 6 关）
7. 灯开了但状态没变，`ActionResult.status` 应该是什么？（第 7 关）
8. 加一个 World 时，`api.py` 要不要改？（第 8 关 + `DEPENDENCY_GRAPH.md` §7）
9. `/inject` 为什么不唤醒 agent？它现在落盘吗？（第 2 关 + 第 6 关）
10. 模型可见的消息能从日志推导出来吗？依据是什么？（第 6 关）

---

## 最应该先读的五个文件

如果只能读五个，按这个顺序：

| 顺序 | 文件 | 为什么 |
|---|---|---|
| 1 | `src/universal_agent/agent/runtime/agent.py` | 主循环，所有不变量在这里守住 |
| 2 | `src/universal_agent/core/session/log.py` + `surface.py` | 事实层，理解"日志即事实" |
| 3 | `src/universal_agent/agent/tools/executor.py` | 工具流水线 + policy + 两个 stage |
| 4 | `src/universal_agent/app/product/runtime.py` | 装配：所有能力怎么被拼起来 |
| 5 | `src/universal_agent/agent/runtime/context.py` | 纯函数装配，连接事实层与 LLM |

这五个读完，你就知道"一次任务从哪来、经过什么、到哪去"。
`llm/`、`worlds/`、`extensions/` 可以按需再展开。
