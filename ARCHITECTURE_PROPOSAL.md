# Universal Agent 架构提案

> 状态：**提案，未实施**。本文件只做分析与设计，不改任何代码。
> 审计基线：`8e7aead`，63 个 Python 模块 / 8.6k 行，191 例测试全绿。
> 结论若与你的设想冲突，我在对应位置直接写了"不同意"和理由，不迁就。

---

## 0. 先说结论

你提的四层图里，有一层是错的：

```text
Agent Core → Task Runtime → Execution Strategy → PC / Mobile / IoT 各自的循环
                                                  ↑ 这一层不该存在
```

**World 不应该拥有自己的执行循环。** 理由不是"架构洁癖"，而是这个项目参考的对象自己就没这么做：

- DSH 有 `packages/computer-use`，是**唯一 provider 注册槽**，文档原话：
  "It has **no common desktop-operation methods or model-controlled selector**."
  "**Callers coordinate complete observe, act, and verify workflows** across Sessions and separate DSH processes."
- 也就是说，DSH 把"看一眼屏幕 → 点一下 → 再看一眼"当作**模型的编排**，不是框架的循环。
- 它的 CUA 工具是 `cua_run_code`：模型写一段程序，多步操作收在**一次工具调用内部**。

由此得出三个判断，本提案围绕它们展开：

| # | 判断 | 影响 |
|---|---|---|
| J1 | World = **能力包 + 观察模型 + 策略作用域**，不拥有循环 | 不需要为每个世界写一个 Agent Loop |
| J2 | 执行流程的差异下沉到"**一次工具调用内部**"，三档：inline / scripted / goal | Core 一行不改就能覆盖手机与 IoT |
| J3 | **不存在 World Router**。工具命名空间即路由，跨世界任务就是一次普通的 turn | 不需要 Task Planner 拆世界 |

一个补充判断：**现在不要抽象 World**。只有一个实现时抽出来的接口，形状一定是错的——
这是本项目 D-028 已经吃过一次的教训（三档权限合并，"只读工作区但允许跑测试"表达不出来）。
正确顺序是**先有第二个世界，再定接口**。

---

## 1. 项目现状

| 项 | 实测 |
|---|---|
| 分层 | 11 层，方向 `kernel ← llm ← session ← runtime ← product`，旁支 `policy / execution → tools`，`extensions / memory → runtime` |
| 关键约束 | 分层由 `tests/test_layering.py` 用 AST 扫描强制，反向 import 直接红 |
| Agent Loop | `runtime/agent.py`，单 turn / 多 step / 7 元结束原因 / 取消落半截消息 |
| 事件 | 17 类闭集，`session/events.py`，JSONL 追加，seq 连续 |
| 工具 | 9 个内置（文件 6 + shell + todo + task）+ memory 2 个，统一 `ToolDefinition` |
| 执行 | `execution/base.py` 有 `ShellRunner` / `FileSystem` 两个 Protocol，`execution/local.py` 是唯一实现 |
| 权限 | `policy/permission.py`：4 档 mode + glob 规则（末条优先）+ 审批带外通道 |
| 会话 | 事件流即事实，`fold_surface` 重算消息，`surface.replace` 支持压缩遮蔽 |
| 产品 | FastAPI + SSE + React 19，会话 CRUD、工具卡、审批弹窗、计划条、压缩注记 |
| 测试 | 191 例（190 默认 + 1 live），`ruff` / `mypy --strict` / `tsc -b` 全 0 |

已经具备、但你没在手绘图里列出来的能力：**子代理**（`task`）、**上下文压缩**、**计划清单**、**skill / MCP / connector**。

---

## 2. 当前真实架构图

```text
                          ┌─────────────────────────────┐
  CLI (product/cli)  ────▶ │        product/api (HTTP)    │
  Web UI (frontend)  ────▶ │  SSE / 审批 broker / SPA     │
                          └──────────────┬──────────────┘
                                         │
                          ┌──────────────▼──────────────┐
                          │   product/runtime (装配)     │  ← 唯一知道全部的层
                          │  Settings · LlmRegistry      │
                          │  ToolRegistry · SkillRegistry│
                          │  MemoryStore · LocalExecution│
                          └──────────────┬──────────────┘
                                         │
      ┌──────────────────────────────────▼──────────────────────────────────┐
      │                        runtime/agent (Agent Loop)                    │
      │  run_turn → _maybe_compact → _drive(step 循环) → _run_tools          │
      │  PromptBuilder · ContextBuilder · Compactor · SteeringInbox          │
      └───────┬──────────────────┬──────────────────┬───────────────────────┘
              │                  │                  │
   ┌──────────▼──────┐  ┌────────▼────────┐  ┌──────▼─────────────┐
   │ session/        │  │ tools/          │  │ llm/               │
   │ 事件流即事实     │  │ registry        │  │ registry / adapter │
   │ fold_surface    │  │ executor(权限)   │  │ fold / retry / meter│
   │ projection      │  │ builtin: files  │  └──────┬─────────────┘
   └─────────────────┘  │ shell todo task │         │
                        └────────┬────────┘  ┌──────▼─────────────┐
                                 │           │ openai_compat      │
                        ┌────────▼────────┐  └────────────────────┘
                        │ execution/local │  ← Workspace 监狱 / 进程组 / 截断
                        └─────────────────┘
```

一句话概括现状：**这是一个"电脑上的通用 Agent"，而且它对"电脑"的假设散落在三个地方**——
工具签名、执行层、权限规则。这三处正是 World 化要动的地方。

---

## 3. 当前 Agent Loop 到底是什么结构

```text
User 文本
  │  Agent.send() → SteeringInbox(NEXT_TURN)
  ▼
run_turn()                                    runtime/agent.py
  ├─ turn_start 落盘 + flush                  session/log.py
  ├─ _maybe_compact(spec, turn)               runtime/compact.py
  │    └─ 超阈值 → 摘要 → compaction 事件 + surface.replace
  ├─ _drive(turn, spec)
  │    │
  │    ├─ step_start
  │    ├─ 消费 NEXT_STEP 插话（steering）
  │    ├─ _messages()  → ContextBuilder.build(system, surface)   runtime/context.py
  │    │                  └─ 超预算按"消息组"丢最早的，tool 对不拆
  │    ├─ llm.build_request → adapter.stream（7 种 chunk）        llm/
  │    ├─ fold_chunks → assistant/message 落盘（即使中断也落）
  │    ├─ 无 tool_calls → turn_end{completed}
  │    └─ 有 tool_calls → _run_tools()
  │           ├─ tool/call + tool/start 先落盘（崩溃后靠它判断"跑没跑"）
  │           ├─ ToolExecutor.run_batch()
  │           │    ├─ args_model 校验
  │           │    ├─ Policy.check(tool, args, danger) → allow/ask/deny
  │           │    ├─ ask → 带外审批（CLI 终端 / HTTP broker）
  │           │    └─ handler(ctx, args) → ToolOutcome{content, value}
  │           ├─ tool/result 落盘（含 value）
  │           └─ todo_write 成功后补一条 todo/update
  └─ turn_end{reason ∈ 7 元闭集} + flush
```

**每一层对应的代码**：

| 环节 | 文件 | 契约 |
|---|---|---|
| 输入排队 | `runtime/inbox.py` | 双队列：NEXT_TURN / NEXT_STEP |
| 上下文装配 | `runtime/context.py` | 按消息组裁剪，不丢最后一条 user |
| 系统提示 | `runtime/prompt.py` | 五段固定顺序，可插 `ContextSource` |
| 流式与折叠 | `llm/openai_compat.py` → `llm/fold.py` | 只有 stream，没有 chat |
| 工具判定 | `tools/executor.py` | **唯一**权限判定点，fail-closed |
| 落盘 | `session/log.py` + `store.py` | append 同步入缓冲，flush 在三个检查点 |
| 广播 | `runtime/events.py` + `kernel/events.py` | 7 种运行时事件，不落盘 |

这个 loop 的形状本身是好的：它把"副作用"收敛在 `executor → handler` 一处，
把"事实"收敛在事件流一处。**问题不在 loop 的结构，而在它假设了"工具 = 文本进出"。**

---

## 4. 当前架构最大的问题

不是"缺少 World 抽象"。加上它不但不解决问题，还会把问题藏起来。真正的阻碍是四个具体耦合：

### P1 工具与具体执行后端绑死

```python
def build_file_tools(execution: LocalExecution) -> list[ToolDefinition]:   # files.py:60
```

工具签名收的是**具体类**而不是能力协议。`execution/base.py` 里明明有 `ShellRunner` / `FileSystem`
两个 Protocol，但没有一个工具用它。结果：想加"远端电脑"，要么伪造一个 `LocalExecution`，
要么改九个工具。

### P2 没有"观察"这个概念

`ToolOutcome` 是 `{content: str, value: JsonValue}`，`value` 是自由 JSON，没有 schema。
于是：

- 截图、UI 树、设备状态无法被**结构化地**表达，只能塞进 `content` 的一段文字；
- 前端只能按工具名硬编码渲染（`ToolCard.tsx` 里 5 个 `if`）；
- **"现在屏幕上是什么"无法作为决策输入**——而这正是手机/桌面自动化的核心。

DSH 的 `defineTool` 是 "typed parameters **and outputs**, ... optional UI presentation"。
我们只有 typed parameters。

### P3 step 粒度太细，预算按"动作数"算

`AgentConfig.max_steps = 24`。一次 `observe → act → observe → verify` 至少 2 个 step。
手机上一个"把地址填进表单"的任务轻松 15 个动作，直接耗尽预算给出 `blocked`。
而且每次 observe 都要重新发一遍完整 prompt —— token 成本是线性叠加的。

### P4 权限模型没有"世界/实体"维度

`Rule` 只有 `tool` / `argument` / `value_pattern` 三个匹配维度。
`home.light_on` 和 `computer.shell` 在策略里长得一样，都是"某个工具被允许"。
但这两件事的风险完全不同：前者是"可以被邻居看见"，后者是"文件没了"。

顺带一个小的但会咬人的问题：`ToolRegistry.sanitize_tool_name` 把 `.` 换成 `_`，
所以 `home.light.on` 会变成 `home_light_on`，**名字里的世界边界被抹平了**。

### P5 长输出只有"截断"，没有"落盘"

`truncate_middle` 保留头尾、切掉中间，明确写出省略了多少字节。诚实的截断，但**内容真的丢了**。
截图（几百 KB）、UI 树（几千行）、设备日志——这些恰恰是 World 场景的主要输出。
DSH 为此单独有 `packages/spill`：存到上下文外，返回 locator + 检索指引，**存储失败时保留原结果**。

---

## 5. Universal Agent 总体架构（我的版本）

```text
┌──────────────────────────────────────────────────────────────────────────┐
│  Agent Core（不变量层，加 World 不许改这里）                                │
│                                                                          │
│  Turn / Step 循环 · 事件流 · Context 装配 · 压缩 · 取消 · 重试            │
│  唯一的扩展点：ContextSource（prompt）· ToolHandler（动作）· Policy（判定）│
└───────────────────────────────┬──────────────────────────────────────────┘
                                │  只认两样：ToolSchema / ToolOutcome
┌───────────────────────────────▼──────────────────────────────────────────┐
│  Capability Layer（原来的 Tool 层，语义扩一档）                            │
│                                                                          │
│  Capability = 名字 + 参数 schema + **输出 schema** + 危险级 + 所属 world   │
│  三档执行形态：inline / scripted / goal                                    │
└───────────────────────────────┬──────────────────────────────────────────┘
                                │  只认协议：FsPort / ShellPort / ScreenPort
┌───────────────────────────────▼──────────────────────────────────────────┐
│  World Layer（适配层，可以有很多个，彼此不知道对方存在）                     │
│                                                                          │
│  computer(本地/容器/SSH)   mobile(ADB/Appium)   home(MQTT/HTTP)   mock     │
│  每个 World 提供：端口实现 + 观察模型 + 策略作用域 + 撤销能力（可选）        │
└──────────────────────────────────────────────────────────────────────────┘
```

关键差异：

1. **没有 "World Runtime"**。World 不是运行时，是**一组端口的实现 + 一份元数据**。
2. **Execution Strategy 不是一层**，是一个工具调用的三档形态（见 §7）。
3. **Task 不是新层**。现在的 turn 就是 task 的执行单元；多 task 编排靠子代理，不需要 Task Runtime。

> 不同意你的分层：`Task Runtime` 与 `Execution Strategy` 单独成层，会让"一个 turn 该用什么循环"
> 变成运行时要做的决策，而这个决策没有可靠依据（见 §9 的反例）。它们应该是**数据**（配置）
> 和**工具内部的控制流**，不是层。

---

## 6. World 与 Capability 的定义

```python
# 概念草图，不是最终代码

class WorldSpec:                     # 元数据，不是运行时对象
    name: str                        # "computer" / "home" / "mobile"
    observation: type[BaseModel]     # 这个世界的"当前状态"长什么样
    policy_scope: str                # 安全作用域，见 §10
    reversible: bool                 # 动作是否可撤销（决定审批强度）

class Capability:                    # 就是 Tool，只是多了归属与输出契约
    world: str
    name: str                        # "light_on"
    args: type[BaseModel]
    output: type[BaseModel] | None   # 观察/结果的结构
    danger: DangerLevel
    form: Literal["inline", "scripted", "goal"]   # 执行形态
```

### 一个 World 必须提供什么

| 提供物 | 是否必须 | 说明 |
|---|---|---|
| 端口实现（Fs / Shell / Screen / Device） | 至少一个 | 没有端口的世界只能"观察"，做不了事 |
| 观察模型（`observation` schema） | 必须 | 否则模型无从判断"现在什么状态" |
| 动作（Capability 列表） | 必须 | 否则只是只读监测 |
| 验证方式 | **可选** | 默认就是"动作后重新 observe，让模型自己比" |
| 撤销能力 | 可选 | 有则审批可以更松，没有则更严 |
| 策略作用域 | 必须 | 决定默认危险级与审批强度 |

### 几个概念该不该存在

| 概念 | 判断 | 理由 |
|---|---|---|
| `World` | **要**，但只是命名空间 + 元数据 | 用来分组能力、划分策略作用域、给 UI 分组 |
| `Adapter` / `Provider` | **要**，等价于"端口实现" | 换后端（本地/容器/远端）不改能力定义 |
| `Capability` | **要**，就是 Tool | 不新造一层"能力"，避免两套注册表 |
| `Observation` | **要**，但它是 **Tool 的输出**，不是独立通道 | 见 §6.1 |
| `Action` | **不要**独立概念 | 动作就是 Capability 调用 |
| `Execution Strategy` | **要**，但降级为 Capability 的属性 | 见 §7 |
| `Policy` | **要**，加作用域维度 | 见 §10 |
| `World Router` | **不要** | 见 §9 |

#### 6.1 Observation 为什么是"工具输出"而不是新通道

现在的 `ToolOutcome.value` 已经是结构化载荷（D-025 就是为此加的），只是没有 schema。
把它升级成 `output_model`，收益立刻出现：

- `use` 前校验、`use` 后校验，前端按 schema 渲染（截图 / 状态表 / diff），不再按工具名 if-else；
- 观察结果自动进 `tool/result.value`，**压缩时能被摘要**（"最后一次看到的状态是：灯灭、温度 22"），
  而不是把截图当文本压掉；
- 不需要新增事件类型，不需要新增"观察轮询"，Core 零改动。

反例：如果观察走独立通道（比如 `agent.observe(world)`），就要回答"谁触发、多久一次、
和 step 什么关系、事件怎么记、取消怎么办"——五个新问题，换不来任何表达力。

---

## 7. 执行流程的三档形态（核心设计）

你的直觉——"手机要 observe-act-verify，电脑要 tool-result"——**部分正确，但归因错了**。
不是"世界里决定循环"，而是"**这个动作需要几次往返**"决定形态：

```text
form = inline      一次调用，看结果，继续。            ← 现在的全部工具
form = scripted    一次调用内部跑一段有界程序，回报最终状态。 ← CUA / 批量操作
form = goal        一次调用交给一个有界子循环，只回报结论。   ← 已有：task 子代理
```

三档都**不改 Agent Loop**，只改"一个工具调用内部做什么"。对照表：

| 形态 | 谁在循环 | 典型场景 | 成本 | 适用 |
|---|---|---|---|---|
| `inline` | Agent Loop | `read_file`、`shell`、`home.light_on` | 1 次模型调用/步 | 动作少、结果确定 |
| `scripted` | 工具内部（无模型） | 批量点击、表单填写、多设备编排 | 1 次模型调用 | 动作多但**可预先规划** |
| `goal` | 子 Agent（有模型） | "把这个表单填完"、"排查这个报错" | 1 + N 次 | 动作多且**需要看情况决定** |

关键在 `scripted`：它把"observe-act-verify"收进**一次工具调用**，用**代码**而不是模型来做循环。
DSH 的 `cua_run_code` 就是这个形态——模型写一段操作程序，在受控环境里跑完，回报结果。

### 为什么这比"每个 World 一个循环"好

反例（真实会发生的）：

```text
用户在 PC 上说："帮我把这个网页表单填了"
```

按"World 决定循环"的设计，`computer` world 用 tool loop，于是模型要
`截图 → 看图 → 点击 → 截图 → 看图 → 输入 …`，15 次往返，每次带一张图。

但这件事的本质和手机上的"填表单"**一模一样**。按世界分循环，就会出现
"同一件事在两个 world 里有两套实现和两套 bug"——而它们本该是同一个 `scripted` 能力。

结论：**循环形态取决于任务形状，任务形状取决于动作语义，而不是设备名字。**
设备名字只决定"用哪组能力"。

### 什么时候真的需要独立循环

有一种情况：**长时间、持续、事件驱动**的任务，例如"盯着门口，有人来就开灯"。
它不是"一次 turn 内完成"，而是"后台常驻 + 事件唤醒"。这需要的是**后台任务 + 订阅**，
不是另一个 loop。现在的 `runtime/jobs.py`（进程内 asyncio Job）是它的雏形，
但离"事件驱动唤醒 Agent"还差一个 trigger 机制。这属于 Phase 6+，不在第一阶段。

---

## 8. 三个世界（四个场景）的执行流程对比

注意：**四个场景，两套形态**。这就是"世界不该拥有循环"的最直接证据。

```text
① PC / CLI 任务        ② PC / GUI 任务          ③ 手机任务            ④ IoT 任务
   "跑测试"               "填网页表单"             "在 App 里下单"        "开客厅灯"

   tool_call             observe(截图)            observe(UI树)         read_state
      │                     │                        │                     │
   shell(cmd)            decide                   decide                decide
      │                     │                        │                     │
   result                act(click/type)          act(tap/input)        act(on)
      │                     │                        │                     │
   decide                observe(截图)            observe(UI树)         read_state
      │                     │                        │                     │
   done                  verify                   verify                verify
                         │                        │                     │
                        done                     done                  done

   form = inline        form = scripted          form = scripted       form = inline
   loop = Agent         loop = 工具内部           loop = 工具内部        loop = Agent
```

②③ 的差异只有"观察源"（像素 vs UI 树）与"动作原语"（坐标点击 vs 元素 id），
这两件事恰好是 **World 该提供的东西**；而"看-做-看-验"的顺序，是 **form 该提供的东西**。

④ 是最简单的情形：一次读、一次写、一次读验证。完全可以在一次 turn 里 inline 完成，
不配拥有一个循环。

---

## 9. Cross-World Task 与"不需要 Router"

### 为什么不需要 World Router

```text
用户："晚上回家以后打开客厅灯，同时把电脑上的项目跑起来"
```

如果先做 World Selection：

1. 需要一个分类器（模型或规则）判断"这属于 home + computer"；
2. 分类错了，整轮就废了，而且**错在第一步**，后面所有步骤都在错误的工具空间里；
3. 分类器本身要一次 LLM 调用（延迟 + 成本）；
4. 新增一个 world 就要重新训练/改提示词。

如果让模型在**统一工具空间**里选：

1. 工具名已经带世界（`home__light_on` / `computer__shell`）；
2. 模型看到两个工具，自然分两次调用，**这就是跨世界任务**；
3. 选错了它下一步会看到"工具不存在/参数不匹配"，自己纠正；
4. 新增 world = 新增工具，不需要改任何路由。

跨世界任务在现在的 loop 里**本来就能跑**——`tool_calls` 可以一次返回多个不同世界的调用。
唯一需要新做的是**并发与顺序语义**：开灯和跑测试可以并行，但"先开灯再拍照"不行。

### 什么时候才需要"路由"

只有一种：**工具多到 schema 装不下**（比如 12 个世界 × 15 个能力 = 180 个工具）。
这时需要的不是"选世界"，而是**按需挂载工具子集**（progressive disclosure）：

- 系统提示里列出"有哪些世界可用"（15 个字的目录）；
- 提供一个 `use_world(name)` 元工具，调用后才把该世界的工具 schema 注入；
- 这是 DSH 的 `skill` 与 `preset` 在做的事，也是我们的 `SkillSource` 已有的机制。

**这是 Phase 5+ 的问题，不是现在的问题。** 现在 9 个工具，装得下。

### 跨世界的真正难点：不是编排，是副作用边界

```text
"打开客厅灯，然后把项目跑起来"
```

前者被邻居看见，后者可能删文件。它们在一次 turn 里，但**不能共用同一个审批档位**。
所以跨世界任务的正确设计是：**策略按作用域分级**，而不是按任务分级（见 §10）。

---

## 10. Permission / Safety / Policy

现在的 `Policy` 是 `mode + (tool glob, argument glob) → decision`。加两个维度就够：

```python
class Rule:
    world: str | None = None        # 新增：作用域，None = 任意
    tool: str = "*"
    argument: str | None = None
    value_pattern: str | None = None
    decision: DecisionKind
```

配套三条规则：

1. **作用域默认档位**：`computer` 沿用现有三档；`home`/`iot` 默认 `ask`（物理世界不可撤销）；
   `mobile` 默认 `ask`。用户可以为某个 world 单独设 `allow`，但**不继承** computer 的设置。
2. **不可撤销优先**：`WorldSpec.reversible = False` 且 `DangerLevel.DESTRUCTIVE` 的动作，
   即使全局 `allow` 也要问一次。理由是"按错了不能 Ctrl-Z"。
3. **审批要说明作用域**：`ApprovalRequest` 加 `world` 与 `target`（"客厅灯"/"iPhone 15"），
   否则用户看到"允许 light_on？"根本不知道是哪个灯。

这里有一个必须你拍板的问题：**物理动作的审批能不能"记住 5 分钟"**。
我的建议是**不能**——`remember for session` 只对 computer 生效，物理世界每次都要确认。
但这会让"开三盏灯"变成三次弹窗，体验很差。备选是"同一 world 同一 capability 在一次 turn 内只问一次"。

---

## 11. Tool / Skill / MCP 与 World 的关系

四者的边界必须说清，否则会长出四套重叠的注册表：

| 概念 | 是什么 | 与 World 的关系 |
|---|---|---|
| **Capability / Tool** | 一次可被模型调用的动作 | World 的**组成部分**，带 `world` 字段 |
| **Skill** | 一段提示词 + 允许的工具子集（怎么做事的知识） | 跨 World，可以引用多个 world 的能力 |
| **MCP server** | 外部工具来源（协议） | 可以**实现**一个 World 的端口，但不是必须 |
| **Connector** | 带凭据的 HTTP 工具批量导入 | 同上，适合 `home` 这类"一堆 REST 设备" |

判断：
- **不要**为 World 新造注册表。World 只是 `ToolDefinition.world` 的一个取值 + 一份元数据。
- MCP **不是** World 的替代品。MCP 解决"怎么接进来"，World 解决"接进来之后归哪个作用域"。
  一个 home World 可以完全由 MCP server 提供能力，但策略、观察模型仍归 home。
- Skill 是**跨世界**的：`"出门前检查"` 这个 skill 会同时用到 `home`（关灯）与 `computer`（锁屏）。

---

## 12. Session / Memory / Context

三条不改，一条要改：

| 组件 | 结论 |
|---|---|
| **Session** | 不改。事件流已经是世界无关的；`tool/call` 里加 `world` 字段即可（可选，`world` 也能从工具名推） |
| **Context** | 要改一处：`estimate_chars` 对 `ImageBlock` 只算 24 字符，多模态内容会严重低估预算。按图片的 token 估算（或至少在压缩时优先保留最近一张截图） |
| **Memory** | 不改结构，但**加 namespace**：`home/light/客厅` 这类实体 id 必须带 world 前缀，否则两个世界的 `light_1` 会撞 |
| **Timeline** | 不需要。现在没有跨世界的时间概念，加一个"世界时间线"是没有需求的功能 |

一个真实风险：**多模态内容进事件流**。截图如果 base64 落进 JSONL，一个会话 50 MB。
必须走"附件存储 + 引用"（DSH 的 `attachment` 包），而不是直接塞事件。
这属于引入新依赖，需要你决定（见 §15 的 Q3）。

---

## 13. 新增一个 World 的标准流程（以 Robot 为例）

```text
1. 定义 RobotWorld 的观察模型
   class RobotObservation(BaseModel):
       pose: tuple[float, float, float]
       holding: str | None
       battery: float
       estop: bool

2. 实现端口（Adapter 层，不碰 Core）
   class RobotPort(Protocol):
       async def read_state() -> RobotObservation
       async def move_to(pose) -> None
       async def grasp(object_id) -> None

3. 定义能力（每个都是一次 Tool 调用）
   robot__move_to(pose)      danger=EXEC   form=inline
   robot__grasp(object_id)   danger=DESTRUCTIVE  form=inline
   robot__run_task(goal)     danger=EXEC   form=scripted  ← 多步动作收在一次调用里
   robot__observe()          danger=READ   output=RobotObservation

4. 声明元数据
   WorldSpec(name="robot", observation=RobotObservation,
             policy_scope="physical", reversible=False)

5. 装配（唯一需要改的地方）
   Runtime.create() 里 registry.extend(build_robot_tools(port))

6. 权限
   默认 ask；DESTRUCTIVE + 不可撤销 → 强制每次确认；estop=True 时全拒

7. 测试
   端口用 fake（内存状态机），跑三个用例：
     - 观测 → 抓取 → 再观测（状态确实变了）
     - estop 时所有动作被拒
     - 取消时机械臂回到安全位（如果有这种能力）
```

**不需要动的**：`agent.py`、`context.py`、`session/*`、`llm/*`、`policy/permission.py`（只加字段，不改逻辑）、
前端（工具卡按 `output` schema 自动渲染）。**需要动的**：`product/runtime.py` 的装配函数。
这个边界就是"World 化成功"的定义。

---

## 14. 分阶段路线（重排了你的顺序）

你的顺序是"先抽象 Execution Runtime，再加 Mock World"。我建议**反过来**：

| Phase | 内容 | 为什么这个顺序 |
|---|---|---|
| **0. 现状锁定** | 当前 PC Agent 已可用（191 例）。补两件纯增量：**spill**（大输出落文件）、**工具 output schema** | 这两件是所有 World 的公共前提，且不改任何现有行为 |
| **1. Mock World** | 内存假世界（3 个设备、状态机），5 个能力，**Core 零改动** | 用真实需求逼出接口，而不是先设计接口 |
| **2. 端口化** | 把 `build_file_tools(LocalExecution)` 改成 `FsPort/ShellPort`；`ToolDefinition` 加 `world` / `output` | 此时才知道该抽什么 |
| **3. PC 行为不变验证** | 191 例全绿 + 真实链路回归 | 抽象的唯一验收标准 |
| **4. 第二个真实世界** | 建议 **home (MQTT)** 而不是 mobile | MQTT 的观察/动作模型最简单，能验证 form=inline 与作用域策略；mobile 涉及截图/UI 树，成本高 |
| **5. Mobile** | ADB/Appium 端口 + `scripted` 形态 + 多模态预算 | 这时才需要附件存储与图片估算 |
| **6. 跨世界** | 多工具并发 + 分作用域审批 + `use_world` 元工具（若工具数超限） | 有 2 个世界之后才知道编排缺什么 |

**你的 Phase 2（抽象 Execution Runtime）我建议降到 Phase 2，而不是第一步**：
现在抽，只能抽出"文件 + shell 的抽象"，那正是最容易抽错的一种。

---

## 15. 每个阶段的验收标准

| Phase | 验收（可执行，不靠感觉） |
|---|---|
| 0 | 一次 `cat` 大文件不再丢内容，工具结果里是 locator；`ruff`/`mypy`/191 例全绿 |
| 1 | Mock World 的任务在一个**普通 turn** 里完成；`git diff --stat` 显示 `runtime/` 与 `session/` **零改动** |
| 2 | 9 个内置工具的签名不再出现 `LocalExecution`；分层测试仍绿 |
| 3 | 191 例全绿 + `ua run "..."` 真实链路输出与 Phase 0 完全一致 |
| 4 | 一个真实设备（或 mosquitto 本地 broker）上完成"读状态 → 开灯 → 验证"；审批弹窗显示目标设备名 |
| 5 | 手机上一个 5 步操作在 `scripted` 形态下用 **1 次**模型调用完成；中途取消能停 |
| 6 | 一句"关灯同时跑测试"能在一个 turn 内完成，且两次调用的审批互相独立 |

---

## 16. 第一阶段该做什么（我的建议）

**不做 World 抽象。做两件"无论走哪条路都要做"的事，加一个 Mock World 探路。**

### 必做 1：spill（大输出落文件）

- 工具结果超过 `maxInlineTokens` → 写进 `.ua/spill/<session>/<call_id>.txt`，结果里回
  `"[已落盘 84 KB → spill/xxx.txt] 前 200 行如下：…"`；
- **存储失败时保留原结果**（DSH 的做法），不能因为落盘失败让模型什么都拿不到；
- 收益：`grep` 全仓、`shell` 大日志、未来的截图/UI 树，都靠它。

### 必做 2：`ToolOutcome` 的 output schema

- `ToolDefinition.output_model: type[BaseModel] | None = None`；
- 有它就校验 `value`，没有就保持现状（**向后兼容，零风险**）；
- 收益：UI 可以按 schema 渲染；压缩能把"最后一次观察"摘要成一句状态。

### 探路：Mock World

- 一个内存世界：客厅灯（开关/亮度）、温度计、门锁；
- 5 个能力：`mock__observe`、`mock__light_on`、`mock__light_off`、`mock__set_brightness`、`mock__lock`；
- 只改 `product/runtime.py` 的装配 + 新增 `tools/builtin/mock_world.py`；
- 目标：跑通"看状态 → 开灯 → 再看状态确认"，并记录**这次到底被迫改了哪里**。

这一步的产出不是功能，是**一份"需要改哪里"的清单**——那份清单才是 World 接口的真实需求。

---

## 17. 需要你决定的四件事

### Q1 循环归属（最重要）

- **A（我的推荐）**：World 不拥有循环；形态由 Capability 的三档 `form` 决定。
  优点：Core 稳定，同一件事不会有两个实现；缺点：`scripted` 形态需要模型会写脚本（弱模型会退化）。
- **B（你的原图）**：每个 World 一个 Execution Strategy 实现。
  优点：每个世界的逻辑可以写到最顺手；缺点：N 个世界 N 套循环，跨世界任务要写 N² 条衔接路径。

### Q2 物理世界的审批记忆

- **A（我的推荐）**：不可撤销动作每次确认；同一个 capability 在一次 turn 内只问一次。
- **B**：`allow` 档对物理世界也生效（用户自己承担）。
- **C**：引入"时间窗"（5 分钟内同类动作不再问）。C 最好用，但要新状态机。

### Q3 多模态存储

截图/base64 进事件流会让会话文件膨胀到几十 MB。
- **A（我的推荐）**：Phase 0 就把 spill 做成"内容寻址存储"，图片同路径（`sha256` 命名 + 引用）。
- **B**：只做文本 spill，图片等做 Mobile 时再解决。

### Q4 第一个真实 World

- **A（我的推荐）**：home / MQTT（本地 mosquitto 即可，无需硬件，协议简单）。
- **B**：mobile / ADB（真机或模拟器，价值高但成本高，涉及截图与 UI 树）。
- **C**：browser / Playwright（复用现有前端测试能力，但和 computer 场景重叠）。

---

## 附录：DSH 的实际做法（原文摘录）

| 结论 | 出处 | 原文 |
|---|---|---|
| computer-use 只是 provider 注册，不含循环 | `docs/subsystems/computer-use.md` | "It has **no common desktop-operation methods or model-controlled selector**." |
| observe/act/verify 由调用方编排 | 同上 | "**Callers coordinate complete observe, act, and verify workflows** across Sessions and separate DSH processes." |
| 多步操作收在一次工具调用里 | 同上 | `cua_run_code` 暴露给 MCP 客户端，"each connection owns one Agent whose programs retain application and window objects" |
| 工具要有 typed outputs 与 UI 呈现 | `packages/core/tools/README.md` | "declare typed parameters **and outputs**, cooperative timeouts, parallel-safety, and optional UI presentation" |
| 长输出落盘是独立能力族 | `packages/spill/README.md` | "stores full text outside the model's context and returns a locator with retrieval guidance" |
| 存储失败要保留原结果 | 同上 | "keeps the original result on storage failure" |
| 没有 "World" 这个概念 | `packages/` 全目录 | 只有 `computer-use` / `browser-use` / `shell` / `fs` 这些 capability 族 |

结论：**DSH 用"能力族 + 端口 + 策略"解决了同一件事，没有引入 World 层。**
我们要做的不是发明一个新层，而是把现有 Tool 层扩出 `world` 与 `output` 两个字段，
再让"多步动作"以 `scripted` 形态进入工具内部。
