# 依赖关系图（基于源码，区分七种关系）

> 快照 2026-12-11。AST 扫描 `src/universal_agent/**/*.py`：124 文件，
> **248 条跨层 import 语句 / 46 条唯一跨层依赖边**。
> 全部 46 条边都在 `tests/test_layering.py:55-83` 的 `ALLOWED` 表内（该文件 `:210` 的测试保证）。
>
> **警告**：import 不等于运行时调用。下面每张图都标了关系类型。

---

## 0. 关系类型图例

| 记号 | 类型 | 判定依据 | 是否运行时必然发生 |
|---|---|---|---|
| `──i──>` | import 依赖 | AST ImportFrom | ❌ 可能只是类型注解 |
| `──n──>` | 对象实例化 | 源码里的 `Class(...)` | ✅ 执行到那行就发生 |
| `──m──>` | 方法调用 | 源码里的 `obj.method()` | ✅ 执行到那行就发生 |
| `──|>` | 继承 | class 声明的基类 | ✅ 类型关系 |
| `──·──>` | 接口实现 | Protocol + 注入（非继承） | ✅ 装配后成立 |
| `──e──>` | 事件 / 回调 | `bus.emit/on/waterfall` | ⚠️ 取决于有没有监听者 |
| `──r──>` | 动态注册 | `registry.extend(...)` | ✅ 装配时发生 |

---

## 1. 模块依赖图（import 层，46 条边）

```mermaid
graph BT
  K["core/kernel"] --> L["core/llm"]
  K --> P["core/policy"]
  K --> E["core/execution"]
  S["core/session"] --> K
  S --> L
  T["agent/tools"] --> K
  T --> L
  T --> P
  T --> E
  R["agent/runtime"] --> K
  R --> L
  R --> P
  R --> S
  R --> T
  X["agent/extensions"] --> R
  X --> T
  M["agent/memory"] --> R
  M --> T
  W["app/worlds"] --> T
  W --> P
  V["app/visual"] --> T
  O["core/observability"] --> S
  PD["app/product"] --> R
  PD --> W
  PD --> X
  PD --> M
  PD --> V
  PD --> S
```

**要点**（全部 `[代码]`，证据 `tests/test_layering.py:86-102`）：

- 方向单向：`core` 不知道 `agent`，`agent` 不知道 `app`。
- `runtime` **禁止** import `extensions` / `memory` / `product`——反向依赖会红。
- `worlds` **禁止** import `runtime` / `session` / `product`，也禁止跨 world import。
- 唯一例外：`extensions` / `memory` 依赖 `runtime.prompt.ContextSource`（协议），
  注释在 `test_layering.py:63-64`。

---

## 2. 核心类关系图（组合 + 继承 + 协议）

```mermaid
graph LR
  RT["Runtime<br/>app/product/runtime.py:129"] -->|n 构造| AG["Agent<br/>agent/runtime/agent.py:163"]
  RT -->|n 构造| TR["ToolRegistry<br/>agent/tools/registry.py:35"]
  RT -->|n 构造| SL["SessionLog<br/>core/session/log.py:62"]
  RT -->|n 构造| EX["ToolExecutor<br/>agent/tools/executor.py:80"]
  AG -->|m 持有| SL
  AG -->|m 持有| TR
  AG -->|m 持有| EX
  AG -->|n 构造| CB["ContextBuilder<br/>context.py:139"]
  AG -->|n 构造| CP["Compactor<br/>compact.py:112"]
  AG -->|n 构造| DI["DriftDetector<br/>drift.py:51"]
  AG -->|n 构造| IN["SteeringInbox<br/>inbox.py:37"]
  SL -->|n 持有| JS["JsonlStore<br/>core/session/store.py:77"]
  EX -->|m 使用| POL["Policy<br/>core/policy/permission.py:108"]
  EX -->|m 使用| BUS["TypedEventBus<br/>core/kernel/events.py:38"]
  CS["ContextSource<br/>prompt.py:53"] -->|继承| AM["AgentsMdSource:39"]
  CS -->|继承| SK["SkillSource<br/>extensions/skill.py:214"]
  CS -->|继承| ME["MemorySource<br/>memory/store.py:103"]
  HS["HomeStore Protocol<br/>home/caps.py:44"] -->|实现| MQ["MqttHomeStore"]
  HS -->|实现| HA["HaHomeStore"]
```

**继承与协议的差别**：

- `AgentsMdSource` / `SkillSource` / `MemorySource` 是**真继承** `ContextSource`。
- `MqttHomeStore` / `HaHomeStore` 是**结构化实现** `HomeStore` Protocol，
  没有 `class X(HomeStore)` 这行——靠 `build_home_tools(store)` 的参数类型约束。
  `MobileStore`（`app/worlds/mobile/caps.py:124`）**故意长得不同**（observe 是 async），
  不要为"统一"而合并。

---

## 3. Agent Runtime ↔ ToolExecutor

```mermaid
sequenceDiagram
  participant A as Agent._run_tools():700
  participant L as SessionLog
  participant X as ToolExecutor.run_batch():303
  participant E as ToolExecutor.run():131
  participant P as Policy.check():108
  participant W as World ToolDefinition.handler

  A->>L: tool_call() + tool_start()
  A->>L: flush(durable=True)
  A->>X: run_batch(calls, ctx)
  X->>E: run(call, ctx)（串行或 gather）
  E->>E: _pre_execute()（waterfall）
  E->>P: check(name, 实际参数, danger)
  P-->>E: allow / deny / ask
  E->>W: _execute() → handler(ctx, args)
  W-->>E: ToolOutcome（含 ActionResult 五态）
  E->>E: _post_execute() → _maybe_spill()
  E-->>A: ToolRun
  A->>L: tool_result() + 漂移记录
```

**关键**：Agent **不认识** World。它只把 `ToolCallBlock` 交给 executor，
executor 从 `ToolRegistry` 拿到 `ToolDefinition.handler`（闭包，捕获了具体 store）。
这条动态注册链是"Agent 不依赖设备"的实现机制。

---

## 4. ToolExecutor ↔ World（动态注册，不是 import）

```mermaid
graph LR
  RC["Runtime.create():181"] -->|r 注册| RG["ToolRegistry"]
  H["build_home_tools(store)"] -->|r 返回定义| RG
  M["build_mobile_tools(store)"] -->|r 返回定义| RG
  WB["build_web_tools(seam)"] -->|r 返回定义| RG
  RG -->|m schemas()| TS["Agent._tool_specs():500"]
  RG -->|m get(name)| TE["ToolExecutor.run():131"]
  TE -->|m handler(ctx,args)| HS["HomeStore 方法<br/>caps.py:44"]
  TE -->|m handler(ctx,args)| MS["MobileStore 方法<br/>caps.py:124"]
  HS -->|m| DEV["MQTT / HA"]
  MS -->|m| ADB["adb 命令"]
```

**证据**：

- 注册：`Runtime.create()` 里 `tools.extend(build_home_tools(home_store))` 等（`:213+`）。
- 工具定义持有闭包：`ToolDefinition.handler`（`types.py:156` 的 `ToolHandler` 类型）。
- `ToolExecutor` 只 import `agent.tools.*`，**不 import 任何 `app.worlds.*`**
  （分层守门保证）。这是"接口实现"关系，不是 import 关系。

---

## 5. Product Runtime ↔ Agent（装配与常驻）

```mermaid
graph LR
  APP["api.py::create_app():254"] -->|n| RT["Runtime.create():181"]
  CLI["cli.py::main():345"] -->|n| RT
  RT -->|n| AG["Agent"]
  APP -->|r 缓存| RES["residents<br/>api.py:248"]
  RES -->|n 持有| LOG["SessionLog"]
  RES -->|n 持有| AG
  APP -->|m rebind| AG
  APP -->|m inject / send| AG
  AG -->|m| TURN["run_turn():312 → _drive():514"]
```

**工作区新增的常驻路径**（`[代码]`，相关测试 `tests/test_inbound.py`）：

- `_resident():386` 命中缓存时 `rebind=True` 换本轮 bus/executor/config；
  `/inject` 用 `rebind=False`，**不启动 turn 就不换参数**。
- `Agent.status:239` 让 API `/status` 回答"这个会话现在忙不忙"。
- `Agent.rebind():264` 在 `_running=True` 时拒绝（`agent.py:281`），
  防止同一次工具调用前后看到两套策略。

---

## 6. 事件 / 回调关系（⚠️ 取决于监听者）

| 事件名 | 派发档位 | 生产调用点 | 监听者 |
|---|---|---|---|
| `agent/turn-start` / `turn-end` | emit | `agent.py:248/278` | SSE（`api.py`）、CLI |
| `agent/step-start` / `chunk` / `assistant` / `tool-*` | emit | `agent.py` 多处 | 同上 |
| `agent/drift` | emit | `_raise_drift():782` | UI 提示 |
| `tools/pre-execute` | waterfall | `executor.py:199` | **当前无生产 handler**（测试有） |
| `tools/post-execute` | waterfall | `executor.py:264` | 同上 |
| `agent/pre-step` | waterfall | `agent.py:475` | 同上 |

**注意**：`waterfall` 没有监听者时原样返回载荷，调用点**仍会执行**——
所以"插口通了"和"有人用插口"是两件事。

---

## 7. 文档与代码不一致（记录，不修改）

| 文档说法 | 代码事实 | 证据 |
|---|---|---|
| `ROADMAP.md:34` "不变量 2 没守住——inbox 是内存 deque" | **仍成立**（`inbox.py:37-40`），但 `inject` 已在 API + Agent 层实现（`agent.py:251`、`api.py:621`），只是仍不落盘 | 本次核对 |
| `DSH_FEATURE_MAP.md` "无事件总线 / MCP/Skill/Subagent 全 ❌" | **过时**：`TypedEventBus`、`extensions/`、`builtin/task.py` 均已存在 | 本次核对 + `ENGINE_GAP.md` §7 |
| 本报告之前生成的 `AGENT_ARCHITECTURE_AUDIT.md` §5 写 "inject 部分实现" | **准确**，但当时未记录 `residents` / `rebind` 常驻路径 | 工作区新增，见本节 §5 |
| `MAP.md` | 模块职责与文件索引整体准确；**未登记**工作区新增的 `status/inject/rebind/_run_turn` 与 `tests/test_inbound.py` | 不自行修改，交你判断 |

`UNKNOWN`：`app/product/desktop.py` 的装配路径、`core/kernel/container.py` 的实际用途、
前端与 HTTP 的完整事件订阅清单——本次未逐行确认。
