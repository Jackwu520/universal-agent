# Universal Agent — 架构设计

> 状态：**Phase 0–16 已落地**，实现现状见 §15
> 版本：0.1.0-dev1 ｜ 最后更新：2026-12-03
> 参考实现：`deepseek-harness-master/`（TypeScript / Cordis），研究结论见 `docs/research/`

本文档不是"愿景描述"，而是**施工图**：每一条设计都对应到将要写的模块、以及一个可验证的测试。
凡是尚未决定的，写进 `DECISIONS.md` 的 P-xxx 待确认项；凡是刻意不做的，写进第 13 节。

---

## 0. 读法

| 文档 | 职责 |
|---|---|
| `ARCHITECTURE.md`（本文） | 系统形状：分层、契约、时序、不变量 |
| `DECISIONS.md` | 已决 ADR + 待你确认的 P 项 + 刻意未实现的东西与临时方案 |
| `docs/research/` | 对 DSH 的源码级研究（只读资料，改代码前先改这里） |

---

## 1. 第一性原理

DSH 的架构可以压缩成五个判断句。这五句决定了整个 Runtime 的形状，比任何模块划分都重要。

**① 日志是唯一事实层，其余全是投影。**
不是"内存里维护 messages，顺便存个档"，而是"只有日志，messages 是每次请求前从日志重新折叠出来的结果"。
`packages/core/agent-loop/src/agent.ts` 的第一行注释就是这句：*Every request is derived from the session log.*

**② 驱动是状态机，不是 while 循环。**
`idle / running / maintenance` 三态；同一时刻只有一个 driver；`send()` 只是往 inbox 插一条并尝试唤醒；
唤醒失败就 latch，等 driver 收敛时重放。`whenIdle()` 是唯一的同步点。
这解决的不是"能不能跑"，而是"运行中又来一条消息怎么办、取消到一半怎么办"。

**③ turn 与 step 是两级时间尺度。**
turn = 一次"用户意图的处理"；step = 一次 LLM 调用 + 它产出的那批工具调用。
每条 turn 必须以 `turn/end{reason}` 收尾，reason 是 7 元闭集。没有这个收尾，恢复语义就不成立。

**④ 所有能力都是接缝（seam），不是内联逻辑。**
LLM、工具、权限、执行、压缩、Skill、MCP 全部走"注册 -> 快照 -> 调用 -> 结果提交"。
Agent Core 只知道契约，不知道实现。所以换模型、换沙箱、加 MCP Server 都不改 Core。

**⑤ 失败是一等公民。**
工具失败、LLM 失败、取消、超时、非法调用、坏参数、崩溃断电，全部有明确的落盘形态。
不是 try/except 包一层打条日志，而是"每种失败在日志里长什么样、恢复时怎么解释"都定死。

> 判断某个设计是否"够 Agent Runtime"的标准：**把进程 kill -9，重启后能不能解释清楚上一秒发生了什么。**

---

## 2. DSH 机制解剖（源码级）

研究基线：`deepseek-harness-master`，65 个 session 事件类型、62 个顶层包域。以下只保留对**我们**有决策价值的机制。

### 2.1 Agent Loop（`packages/core/agent-loop/src/agent.ts`，726 行）

```
ReactLoopAgent
├── phase: idle | maintenance | running{abort,turn,step,wakeRequested}
├── kick()        while (await this.turn()) {}          ← 外层：连续处理多 turn
├── turn()        append turn/start
│                 while (true):                          ← 内层：连续 step
│                    preStep(target)  ── reject → blocked
│                    append step/start
│                    stepEnd = step(decision)
│                    append step/end
│                    if (turnEnds && inbox.nextStep.empty) → agent/turn-stopping
│                 finally: append turn/end{reason}
└── step()        prepareRequest → systemUpdates → append user msgs
                  → llm.stream → AssistantStreamAttempt → finish
                  → tool batch（并行/顺序） → 结果
```

关键不变量（照抄，不能丢）：

- `max-tokens` 是 **sticky** 的：任一 step 触顶，后续 step 正常完成也不许把 turn 结论降级。
- 每个 step 开始时 `ToolStep.capture()` **冻结本步可见工具集**；本步的 tool call 只能用这批工具。
  这是"MCP 刷新失败不能让工具集凭空变化"的地基。
- 中断时把已生成的半截内容写成 `assistant/message{interrupted:true}`；否则模型会以为自己没说过。
- 取消时对**未启动**的工具调用补写 synthetic `tool/result`（`ABORTED_BEFORE_DISPATCH`）。
  否则下一个请求里会出现"有 tool_call 没有 tool_result"的非法消息序列，多数 provider 直接 400。
- `turn/end` 必须写在 `finally` 里；inbox 的 claim 必须在 `turn/end` 之前 return。

### 2.2 Inbox（`inbox.ts`）

两条队列 + 一条日志：

- `next-turn`：下个 turn 的第一条消息（用户新输入）
- `next-step`：当前 turn 的下一步插入（steering / 注入）
- `claim(target, turn)` / `returnClaims()` / `splice()`；每次 splice 记 `agent/inbox/spliced`，可回放。

`followup()` / `steer()` / `inject()` 三个入口只差"插哪条队列 + 是否唤醒"。

### 2.3 Tool Pipeline（`packages/core/tools/src/pipeline.ts`，876 行）

```
createExecution → prepare → dispatch → complete
                   │          │           │
                   ├ tool lookup（UNKNOWN_TOOL）
                   ├ json-schema 校验（INVALID_TOOL_OUTPUT）
                   ├ guards（快速拒绝）
                   ├ 审批（ask / allow / deny / cancel）
                   └ tools/pre-execute 拦截器
                              ├ 并发安全 → 并行 dispatch
                              └ 否则串行
                              └ commitReady() 按模型顺序提交结果
```

决策是闭集：`PreToolDecision = allow | deny | cancel | ask`，`PostToolDecision = accept | block`。
`isConcurrencySafe()` 只有**严格 `true`** 才并行 —— fail-closed。
结果必须按模型给出 tool_call 的顺序提交，不能按完成顺序，否则消息序列会错位。

### 2.4 Session（`packages/core/session/src/`）

- `append(type, data, {surfaceOp})`，`seq` 从 0 连续；data 必须是 lossless JSON。
- **只有 5 类事件能成为模型可见的 surface 节点**：`system/message`、`developer/message`、`user/message`、`assistant/message`、`tool/result`。
- 其余 60 类（`turn/start`、`step/end`、`approval/*`、`compaction/*`…）是**控制面**，进日志但永不进 prompt。
- `surfaceOp = 'append' | {op:'replace', startSeq, endSeq}`：压缩不是删日志，是加一条遮蔽记录。
  被遮蔽的节点靠 `sourceEventSeqs` 追溯（影子计费靠它）。
- 未知事件类型 **fail-closed**，除非事件自带 `ignorable`。

65 个事件类型里，我们要 V1 实现的约 22 个（见 §5.1），其余按需增补。

### 2.5 LLM（`packages/llm/llm/src/index.ts`）

- 只有 `stream()`，**没有 `chat()`**。完整消息是流折叠的产物。
- 7 种 chunk：`block-start / text-delta / reasoning-delta / tool-call-delta / block-end / usage / finish`。
- 5 种 finish：`stop / tool-calls / max-tokens / aborted / error`。
- `usage` 必须**先于** `finish`（BlockAssembler 取最后一条 usage）。
- 重试是**事件**（`llm/retry` → 退避 → `llm/retry-started`），不是静默重来；否则恢复时对不上账。

### 2.6 System Prompt（`packages/core/system-prompt/src/index.ts`，866 行）

不是"一句 prompt"，而是一个有版本的有序 section 文档：`SECTION_ORDERS` 决定顺序，`assemble()` 产出
`PromptAssembly`，其中 `systemUpdates()` 给出**增量**（`system/message` 事件），只有内容真变了才写。
压缩后置 `needsRebuild`。这是前缀缓存能稳定命中的真正原因 —— 不是"把 prompt 拼得整齐"，而是"没变就一个字节都不动"。

### 2.7 权限（`interaction/*`、`sandbox/*`、`core/scope`）

三个正交旋钮：`permission/preset`（能力）+ `sandbox/mode`（隔离）+ `approval/policy`（谁来点确认）。
审批是**配对审计**：`approval/asked` 与 `approval/decided` 同 id；`unavailable` 一律 fail-closed。
`scopeTarget()` 让子 scope 的审批请求**向上冒泡**到能拍板的父 scope，而不是向下广播。

---

## 3. Python 等价设计

### 3.1 总原则

> **机制照抄，实现重写。**

不照抄的只有三样：语言形态（TS 类型系统 -> pydantic）、并发原语（AbortController -> asyncio + CancelToken）、
打包形态（60 个 npm 包 -> 1 个 Python 包 + 分层测试）。其余机制一律保留，理由见 §3.3。

### 3.2 对照表

| DSH | 我们的 Python | 说明 |
|---|---|---|
| Cordis `Context`（服务容器 + 事件 + 作用域） | `kernel/container.py`：显式 `ServiceContainer`（register/resolve/scope） | Python 无装饰器 DI 生态，显式优于隐式 |
| `ctx.on()` / `ctx.waterfall()` / `ctx.serial()` | `kernel/events.py`：`TypedEventBus`，三档 `emit` / `serial` / `waterfall` | 通用 pub/sub 表达不了"能改写入参的拦截链"，必须自建 |
| `AbortSignal` + `signal.reason` | `CancelToken`（`asyncio.Event` + 闭集 cause） + `Task.cancel()` | 见 §3.4 |
| `AsyncIterable<StreamChunk>` | `AsyncIterator[StreamChunk]` | 1:1 |
| JSONL + zstd 帧 + SQLite segment | JSONL + 批量 fsync +（可选）zstd；SQLite 只做索引 | 见 §7 |
| TS 判别联合 | pydantic v2 判别联合（`Field(discriminator='type')`） | 事件必须是 lossless JSON |
| `ScopeKey` 分层 | 同构 `Scope`（含 parent 链），审批向上冒泡 | 必须保留，subagent 与 World Adapter 都靠它 |
| Cordis 动态插件包 | `Plugin.install(container)` + entry-points | 不做热插拔；重启即重装 |
| 28 个 client 投影 key | 投影注册表 + V1 只实现 8 个 key | 框架先建，key 慢慢加 |

### 3.3 必须保留 / 可简化 / 需重构

**必须保留（丢了就不是 Agent Runtime）**

1. 日志即事实 + surface replace 语义
2. turn/step 两级 + 7 元 `TurnEndReason` + max-tokens sticky
3. inbox 双队列 + claim/return + splice 可回放
4. LLM `stream()` 一等 + 7 chunk + usage 先于 finish
5. 工具四阶段 + 决策闭集 + 并发安全才并行 + 按模型顺序提交
6. 每 step 冻结工具集（capture）
7. system prompt 有序 section + 增量 `system/message`
8. 权限三旋钮 + 审批配对审计 + unavailable fail-closed + scope 上浮
9. 恢复语义：torn tail 截断、`TOOL_NOT_STARTED` / `TOOL_OUTCOME_UNKNOWN`、`assistant/message{interrupted}`
10. 取消原因闭集（user / parent / disposed / hook）
11. 组件容器 + 可拦截事件

**可以简化（Python 侧成本大于收益）**

| 项 | 简化方式 | 理由 |
|---|---|---|
| 28 个投影 + 水位游标 | 注册框架照做，先实现 8 个 key；`asOfSeq` 水位 V1 只支持全量重算 + 缓存 | 正确性优先，性能后置 |
| zstd 帧拼接 / SQLite segment / v0-v4 迁移链 | 只做 `format_version=1`；编解码层留 `upgrade(event)` 钩子 | 没有历史包袱 |
| 4 阶段 pipeline | `create` 合并进 `prepare`，但**保留 exec 快照**语义 | 快照语义才是重点，阶段数不是 |
| PTC / ACP / SDK / telemetry / account / LSP | 不做 | 与"通用 Agent 内核"无关 |
| 插件热插拔 | entry-point 静态加载 | Python 进程模型不支持热卸载干净 |
| 桌面/浏览器审批 UI | CLI 交互 + SSE 事件 | 先把 Runtime 做对 |

**需要 Python 重构（不是翻译，是重新设计）**

1. **并发**：Node 单线程事件循环天然无数据竞争；Python asyncio 也一样，但**阻塞调用会卡死整个循环**。
   所以 `ExecutionBackend` 里所有阻塞操作必须 `asyncio.to_thread` 或子进程，且这是**唯一**允许阻塞的地方。
2. **取消**：`asyncio.Task.cancel()` 抛 `CancelledError`，会穿透 `except Exception`。
   必须建 `CancelToken` 把"谁的取消"显式化，并在 `finally` 里显式 `await stream.aclose()`。
3. **生成器泄漏**：async generator 不 `aclose()` 会漏 httpx 连接。流式读取一律 `async with` + `try/finally`。
4. **类型**：`seq`/`turn`/`step` 用 `NewType` 区分，防止 `turn=step` 这种静默 bug。
5. **打包**：不做 60 个包，做 1 个包 + `tests/test_layering.py` 静态扫描 import 方向。

### 3.4 取消模型（最容易写错的一块）

```python
class CancelCause(StrEnum):
    USER = "user"          # 用户按 ESC / 调 cancel API
    PARENT = "parent"      # 父 agent 取消子 agent
    DISPOSED = "disposed"  # 宿主关闭
    HOOK = "hook"          # 插件拦截器主动中止（带 reason）

class CancelToken:
    cause: CancelCause | None
    def cancel(self, cause) -> None: ...      # 幂等；先记 cause 再 set event
    def raise_if_cancelled(self) -> None: ... # 抛 Cancelled(cause)
    async def wait(self) -> None: ...
```

规则：**cause 只在 abort 之前写入**（DSH 注释明确说 `cancel()` 是唯一 aborter）。
任何 `except` 里判断"是不是取消"，只能看 `token.cause`，不能看异常类型 —— 否则用户取消和真错误会混。

### 3.5 依赖方向（硬约束）

```
product  ──► runtime ──► tools / policy / execution / session / llm / memory
                │                    │
                └────────────────────┴──► kernel（container / events / errors / ids / clock）
extensions ──► tools(contracts) + llm(types)      ✗ 不得 import runtime
worlds     ──► tools + policy + execution          ✗ 不得 import runtime / session / product
```

反向 import 一律视为设计错误，由 `tests/test_layering.py` 在 CI 阶段拦截。

> **实现期修订（World Phase 0.1）**：`worlds` 取代原来规划里的 `world`。它只向下依赖
> "怎么定义工具（tools）、怎么判权限（policy）、怎么落副作用（execution）"，不知道 Agent
> 怎么跑。各 world 之间也禁止互相 import —— 共享的东西上浮到 `tools` / `policy` / `kernel`，
> 不许靠横向 import 抄近路。两条都由 `tests/test_layering.py` 检查。
> 目录本身**不是**一层运行时：没有 `World` 基类、没有 Router、没有 ExecutionStrategy（D-034）。

> **实现期修订（2026-12-03）**：`extensions` 与 `memory` 现在依赖 `runtime.prompt`
> 的 `ContextSource` 协议（它们要实现它），因此这一条边被允许；反向仍然禁止——
> `runtime` 不得 import `extensions` / `memory` / `product`，由专门的守卫用例检查。
> 实际依赖图见 **§15.1**（Phase 4–16 新增了 `policy` / `execution` / `tools` / `extensions` /
> `memory` / `observability` / `product` 七层）。

---

## 4. 分层与模块地图

```
src/universal_agent/
├── kernel/                 基础设施（无业务语义）
│   ├── container.py        ServiceContainer：注册 / 解析 / 子 scope
│   ├── events.py           TypedEventBus：emit / serial / waterfall
│   ├── cancel.py           CancelToken / CancelCause
│   ├── errors.py           AgentError 族（带 code，可序列化）
│   ├── ids.py              SessionId / TurnId / StepId / ToolCallId (NewType)
│   └── clock.py            Clock 抽象（测试可注入）
│
├── session/                事实层
│   ├── events.py           SessionEvent 判别联合（pydantic）
│   ├── log.py              SessionLog：append / 读 / seq 校验
│   ├── store.py            SessionStore 端口：JsonlStore /（后）SqliteIndex
│   ├── surface.py          fold_surface()：事件流 -> 模型可见消息序列
│   ├── projection.py       ProjectionRegistry + asOfSeq 缓存
│   └── repair.py           torn tail / 中断 turn 修复
│
├── llm/
│   ├── types.py            Message / ContentBlock / StreamChunk / FinishReason / Usage
│   ├── adapter.py          LlmAdapter 协议（唯一方法：stream）
│   ├── openai_compat.py    OpenAI /chat/completions 兼容（DeepSeek、Qwen、Ollama、vLLM）
│   ├── registry.py         多 provider / model routing
│   ├── retry.py            退避策略（重试写事件，不静默）
│   └── meter.py            TokenMeter：usage 记账 + 上下文压力
│
├── runtime/                控制层
│   ├── agent.py            Agent driver：kick / turn / step / whenIdle
│   ├── inbox.py            next-turn / next-step / claim / return
│   ├── prompt.py           SystemPromptAssembler（有序 section + 增量）
│   ├── context.py          上下文准备：runtime context 投影
│   ├── compaction.py       摘要式压缩（事务写日志）
│   └── lifecycle.py        Session -> Agent 的装配与释放
│
├── tools/
│   ├── contracts.py        ToolDefinition / ToolRunContext / ToolResult / 决策闭集
│   ├── registry.py         ToolRegistry + ToolStep（快照）
│   ├── schema.py           pydantic/JSON Schema -> provider tool schema
│   ├── pipeline.py         prepare → permission → dispatch → complete / 批处理
│   └── builtin/            todo / ask_user / read_file / write_file / edit_file / shell
│
├── policy/                 permission.py（三旋钮）/ approval.py（配对审计）/ rules.py
├── execution/              port.py（后端协议）/ local.py / sandbox_docker.py（后）
├── extensions/             skill.py / mcp.py / connector.py / plugin.py
├── memory/                 store.py / recall.py（V1 只做会话内 + 项目记忆）
├── observability/          logging.py / trace.py / usage.py
├── product/                api/（FastAPI + SSE）/ cli/ / web/（后）
└── worlds/                 每一类"被操作的外部系统"，各自一个包
    ├── home/               mock.py（内存设备，Phase 0 验证用）→ 未来 mqtt.py / devices.py
    ├── computer/           空占位：等出现第二个 computer 后端（容器 / SSH）再搬 files/shell
    └── mobile/             空占位：等附件存储与 scripted 形态就绪再动（T-35）
```

**为什么不做 monorepo**：Python 的多包分发（poetry workspace / 私有 index）运维成本远高于 TS，
而我们只有一个部署单元。分层用目录 + import 测试守，比拆包更现实。
若将来 World Adapter 需要独立发版，再拆 `universal-agent-world`，届时 `world/` 已只依赖对外契约。

---

## 5. 核心数据模型

### 5.1 Session 事件

事件类型是**闭集**，未知类型拒绝加载（fail-closed）。只登记**已经有写入方**的类型——
每加一个事件，必须同时有写入方、恢复语义、测试，否则就是死后代码。

已实现（Phase 3，14 个）：

| 事件 | 用途 |
|---|---|
| `session/created` | 生命周期起点（含 cwd / parent） |
| `turn/start` `turn/end` | turn 边界 + 7 元结束原因；`turn/start` 兼记本轮**实际生效**的权限档位（D-028） |
| `step/start` `step/end` | step 边界 |
| `tool/call` | 工具调用被采纳（含参数），用于审计与恢复 |
| `tool/start` | dispatch 已开始——**没有它就无法区分"没启动"与"启动了但没结果"**（D-014） |
| `tool/result` | 工具结果（`ToolResultMessage` + 错误码 + 耗时 + 结构化 `value`，D-025） |
| `llm/retry` | 重试可追溯 |
| `system/message` `developer/message` `user/message` `assistant/message` | 消息面（能进 prompt） |

后续各自 Phase 落地时增补：`model/selection`（P6）、`sandbox/mode` /
`approval/policy` / `approval/asked|decided`（P8）、`compaction/*`（P10）、`agent/inbox/spliced`（P4）、
`job/*`（P14）、`hook/*`（P15）。原计划的 `permission/preset` **不做了**——档位改为随
`turn/start` 落盘，理由见 D-028。**不预建**：定义了却没人发的事件，会在恢复逻辑里制造假分支。

信封：

```python
class SessionEvent(BaseModel):
    seq: int                 # 0 起连续，是 replace 区间的地址，断号即静默吞对话
    ts: datetime             # 必须带时区
    type: SessionEventType   # 闭集
    data: dict[str, JsonValue]   # 载荷，lossless JSON
    surface: SurfaceOp | None    # append | replace{start,end}
    source_event_seqs: tuple[int, ...] | None   # 遮蔽溯源
    ignorable: bool = False      # 未知类型的兼容开关（当前恒为 False）
    v: int = 1                   # format_version
```

**为什么是"信封 + 载荷模型"而不是 30 个 class 的判别联合**（D-013）：信封字段对所有事件完全一致，
做成联合会有 30 份重复；只有 5 类消息事件需要强类型（要 fold 成 LLM `Message`），
其余控制面事件只需要"合法 JSON"。信封固定 + 消息载荷走 `Message` 判别联合，
既保住了 fail-closed，又不用为尚未存在的写入方写模型。

### 5.2 消息与流

```python
ContentBlock = TextBlock | ReasoningBlock | ToolCallBlock | ImageBlock
Message      = SystemMessage | DeveloperMessage | UserMessage | AssistantMessage | ToolResultMessage

StreamChunk  = BlockStart | TextDelta | ReasoningDelta | ToolCallDelta | BlockEnd | UsageChunk | FinishChunk
FinishReason = stop | tool_calls | max_tokens | aborted | error
```

`assistant/message` 落盘时是**折叠完成**的消息；流过程中的半截状态只活在内存 + `agent/assistant-stream` 事件里。
中断时把已收到 block 折叠成 `assistant/message{interrupted:true}` 落盘。

### 5.3 工具

```python
class ToolDefinition(BaseModel):
    name: str
    description: str
    parameters: JsonSchema
    concurrency_safe: bool = False      # 只有严格 True 才并行
    kind: Literal["native", "mcp", "skill", "world"]
    source: str                          # 归属：builtin / mcp:<server> / skill:<name>

class ToolRunContext(BaseModel):
    call_id: str; name: str; arguments: dict
    session_id: SessionId; turn: int; step: int
    scope: Scope; cancel: CancelToken
```

结果三态：`success{content, value?}` / `failure{code, message, retryable}` / `blocked{reason}`。
错误码是闭集，新增必须改 `DECISIONS.md`。

模型给出非法 JSON 参数时，`ToolCallBlock` 保留 `arguments_error` 而不抛异常：折叠器不做终审，
让 Tool Runtime 返回 `INVALID_ARGUMENTS`、由模型下一轮自己改参数——比整个 step 失败便宜得多。

---

## 6. 一次 turn 的完整时序

```
POST /sessions/{id}/messages          (product/api)
        │
        ▼
SessionLog.append(user/message)  →  Agent.send(msg, target='next-turn', wake=True)
        │
        ├─ phase == idle ?  → wake_driver(): phase=running, asyncio.create_task(kick())
        └─ phase != idle ?  → latch wakeRequested（driver 收敛时重放）
        │
kick: while await turn():
        │
        ├─ append turn/start{turn}
        ├─ loop:
        │    pre_step(target):
        │       claimed = inbox.claim(target, turn)
        │       tool_step = ToolStep.capture(registry)      ← 冻结本步工具集
        │       assembly  = prompt.assemble(tool_step, selection)
        │       decision  = await bus.waterfall('agent/pre-step', ...)   ← 插件可 reject/改写
        │    append step/start{turn, step}
        │    step:
        │       config, prepared = prepare_request()        ← 冻结模型代（provider/model/params）
        │       append system/message（仅增量，无变化则不写）
        │       append user/message（runtime context 快照，如 cwd/时间）
        │       stream = adapter.stream(request)
        │       async for chunk:  → bus.emit('agent/assistant-stream', frame)  → SSE 推给 UI
        │       finish = 折叠结果
        │       if finish.error/aborted  → append assistant/attempt，走恢复分支
        │       if finish.tool_calls    → append assistant/message
        │                                 pipeline.execute(batch):
        │                                    prepare（lookup / schema / guard）
        │                                    permission.evaluate() → allow | ask | deny
        │                                    ask → bus.waterfall('approval/request') → 等 UI
        │                                    dispatch（并发安全才并行）
        │                                    complete → 按模型顺序 append tool/result
        │                                 → 继续 loop（还有 tool result 要喂回去）
        │       else                     → turn 结束：stop
        │    append step/end{turn, step}
        │    if turn_ended and inbox.next_step.empty: break
        ├─ finally: append turn/end{reason}
        └─ if inbox.has_pending: return True（下一个 turn）  else False
        │
        ▼
phase = idle；latch 的 wake 重放
```

`turn/end` 的 7 种 reason（闭集，禁止新增临时值）：

| reason | 含义 |
|---|---|
| `completed` | 正常结束（模型给最终回答） |
| `blocked` | 插件在 pre-step 拒绝进入（如只读模式禁止写） |
| `error` | 结构化错误（`{code, message}`，来自 LlmError 或 UNKNOWN） |
| `aborted` | 被取消（携带 CancelCause） |
| `max_tokens` | 触顶（sticky） |
| `interrupted` | 进程/流被外部打断，会话需修复后继续 |
| `forked` | 该 turn 是 fork 出来的种子（V1 预留） |

---

## 7. 存储与恢复

### 7.1 磁盘布局

```
runs/
└── <session_id>/
    ├── meta.json          # 标题 / created / cwd / parent_session / format_version
    ├── session.jsonl      # 事件流，唯一事实层，append-only
    └── blobs/<sha256>     # 超大工具结果、图片（内容寻址，避免 base64 进 prompt）
runs/index.sqlite3         # 会话列表 / FTS 检索（可从 jsonl 重建，非事实）
```

一行一个事件：

```json
{"seq":42,"ts":"2026-12-03T04:20:11.832Z","type":"turn/end","data":{"turn":3,"reason":{"kind":"completed"}},"v":1}
```

### 7.2 写入与崩溃

- `append()` 只在内存校验 seq 连续性，然后**批量**写；`flush(durable=True)` 才 `fsync`。
- 强制 flush 的三个检查点（照抄 DSH 的 checkpoint policy）：**发 LLM 请求前**、**执行顶层工具前**、**pre-step 前**。
  这三个点之后崩溃，日志能解释"当时正在做什么"。
- 读时遇到最后一行 JSON 截断（torn tail）：**丢弃该行并物理截断文件**，不抛异常。
- 读时遇到中间行损坏：**拒绝加载**并报 `SESSION_CORRUPT`，不猜。
- 未知事件类型且 `ignorable=false`：**拒绝加载**（fail-closed）。

### 7.3 恢复矩阵

| 崩溃位置 | 日志现场 | 恢复动作 |
|---|---|---|
| `turn/start` 后、`step/start` 前 | 有 turn 无 step | 追加 `turn/end{interrupted}` |
| `tool/call` 后、`tool/result` 前，工具未启动 | 有 call 无 result，且无 `step/end` | 补 synthetic `tool/result{TOOL_NOT_STARTED}` |
| 同上但已启动 | 同上 + 有 dispatch 痕迹 | 补 `TOOL_OUTCOME_UNKNOWN`，提示模型自行核实 |
| `assistant/message` 半截 | 无（流式内容未落盘） | 丢弃本次输出，重试该 step |
| `turn/end` 缺失 | 有 turn 无 end | 补 `{interrupted}`，inbox 中未完成输入回队 |

这些不是"以后再说"，`session/repair.py` + `tests/test_recovery.py` 是 Phase 3 的验收门。

---

## 8. 权限与执行

### 8.1 一个档位（原本设想三个旋钮）

| 取值 | 读 | 写 | 执行 | 场景 |
|---|---|---|---|---|
| `readonly` | ✅ | ❌ | ❌ | 看懂一个陌生仓库、让它在别人的代码上做分析 |
| `ask` | ✅ | 问 | 问 | 默认 |
| `allow` | ✅ | ✅ | ✅ | 自己刚建的分支上重构、批量改 |
| `deny` | ❌ | ❌ | ❌ | 无人值守的兜底默认，**不给 UI 按钮** |

最初设想照搬 DSH 的三个正交旋钮（preset / sandbox / approval）。实现时合并成一个：
`DangerLevel`（read / write / exec / destructive）已经编码了"能做多大的事"，
再叠一层 preset 就是两套语法说同一件事；而 sandbox 根本没做（T-01），
留着 `sandbox/mode` 等于留一个不接线的开关。
合并的代价是"只读工作区但允许跑测试"这类组合表达不出来——等容器后端落地再拆（D-028）。

### 8.2 判定顺序（固定，不许工具自己判断）

```
tool_call
  → 1. registry lookup        （不存在 → UNKNOWN_TOOL）
  → 2. schema 校验            （不合法 → INVALID_ARGUMENTS，让模型自己改）
  → 3. guard 快速拒绝          （只读模式下写操作 → DENIED_BY_POLICY）
  → 4. permission.evaluate()  （返回 allow | ask | deny + reason）
  → 5. ask → 审批通道（CLI / SSE），带超时与取消
  → 6. sandbox 升级检查        （要越界 → 需要显式 approve）
  → 7. dispatch
```

**规则**：任何 tool 实现里出现 `if dangerous: ask_user()` 都算架构违规。审批只发生在 `policy/` 一处。

### 8.3 Execution 后端

```python
class ExecutionBackend(Protocol):
    async def read_file(...) -> bytes
    async def write_file(...) -> WriteResult      # 带 version 守卫，防覆盖
    async def run(cmd: list[str], *, cwd, timeout, env) -> ProcessResult
    async def open_process(...) -> ProcessHandle  # 后台任务用
```

V1 只有 `LocalBackend`（路径白名单 + 超时 + 输出截断 + 凭据过滤）。
`DockerBackend` 留接口，Phase 20 再落地。**不假装做了隔离**：`LocalBackend` 明确标注"非安全边界"，
真正的隔离要么容器要么 VM，写在 `DECISIONS.md`。

---

## 9. 扩展机制

### 9.1 Skill（指令复用，不是代码插件）

```
skills/<name>/
├── SKILL.md        # YAML frontmatter(name/description/when_to_use/allowed_tools) + 指令正文
└── resources/      # 可选附件
```

加载后注入 system prompt 的 `skills` section，并把 `allowed_tools` 收窄给该 turn。
Skill **不新增执行能力**，只改变"模型知道什么 + 能用哪些工具"。这条边界必须守住，
否则 Skill 会变成绕开权限的后门。

### 9.2 MCP（一等公民，但只在 extensions 层）

```
Runtime.create() → extensions/mcp.load_mcp_server() → McpStdioClient → 子进程
```

**已实现**（stdio 传输，只做 tools）：

- 声明式配置：`.ua/mcp.json`（`UA_MCP_SERVERS_FILE`）里写 `name` / `command` / `env` /
  `prefix` / `timeout_s` / `danger` / `danger_by_tool` / `world` / `include` / `exclude` /
  `required`。文件不存在 = 一个进程都不起；**单个 server 起不来默认不阻断启动**
  （MCP 是可选配件），但 `required: true` 时启动失败。
- 工具名 `"<prefix>_<tool>"`，经 `ToolRegistry.sanitize_tool_name` 压成网关能接受的形状
  （MCP server 的工具名常带 `.` 或中文）。
- 参数直接用 server 给的 `inputSchema`（`ToolDefinition.parameters`），handler 只做透传；
  校验发生在 server 侧，客户端不复制一份会过期的 schema。
- `tools/call` 的 `content` 是块数组：`text` 原样收，`image` 解 base64 → `ImageSink`
  → 落盘 → `ToolOutcome.images`（下游 `openai_compat` 会真的把它发出去）。
  **任何块都不许变成空**：落不了盘也要在结果里写明"本来有图，你看不到"。
- 失败可归因：启动失败 `MCP_ERROR`、调用超时 `MCP_TIMEOUT`（带 method）、
  server 返回 error `MCP_ERROR`。客户端自己的等待窗口比执行器看门狗小 5s，
  让"超时"由 `McpTimeout` 报出来，而不是被执行器一刀切成"工具超时"。
- 按工具覆盖 `danger` 是**必需的**：手机任务动辄十步，只读工具（`get_screenshot` /
  `get_ui_elements`）也按 EXEC 算的话，ASK 模式下每步都要点一次同意，通道等于不可用。
  但不能靠猜名字，只能由配置逐个点名。

**MCP 没有"效果断言"的位置**：`isError=false` 只表示服务端没报错。以前接的 PhoneMCP
`tap_element` 点错地方照样返回 `{"status":"success"}`，屏幕熄着时 `get_screenshot`
会返回一张全黑的图并报成功。所以这里**不编造** `ActionResult`，而是在每个工具描述后面
固定跟一句"返回成功不代表副作用生效了，需要确认请用观察类工具复核"（`DEFAULT_NOTE`）。
缺的验证只能由 Agent Loop 用观察工具补，客户端没法代劳。

**2026-12-08 现状**：PhoneMCP 已摘除（`.ua/mcp.json` 的 `servers` 为空），它的 14 个工具
全部并入 `worlds/mobile`——`mobile_list_devices` / `mobile_current_app` 补上了最后两个缺口，
其余 12 个能力原本就有且更优（验证层、闭集按键、滚动闭环）。摘除理由：两套并存时模型
随机挑一套，行为不可预测。MCP 客户端框架保留，以后接别的 server 只需往 `servers` 里加。

**未实现**（有真实需求再补，见 `DECISIONS.md`）：http/sse 传输、resources / prompts、
两阶段 generation swap、`~/.universal-agent/credentials.json` 凭据库。

### 9.3 Connector

Connector = 带凭据的 MCP Server 或轻量 SDK 适配器，产出 `ToolDefinition(kind="connector")`。
凭据存 `~/.universal-agent/credentials.json`（600），不进 session 日志，不进行环境变量继承。

### 9.4 Plugin

```python
class Plugin(Protocol):
    name: str
    def install(self, c: ServiceContainer) -> None: ...
    def uninstall(self) -> None: ...
```

入口：`pyproject.toml [project.entry-points."universal_agent.plugins"]`。启动时装配，不支持运行时卸载。

---

## 10. 产品层与 World Adapter

- `product/api`：FastAPI。会话 CRUD（`GET/POST /sessions`、`PATCH/DELETE /sessions/{id}`）、
  流式对话（`POST /sessions/{id}/stream`，SSE）、取消（`POST .../cancel`）、
  带外审批（`GET/POST /sessions/{id}/approvals`）、能力发现（`/tools`、`/skills`）、
  工作区浏览（`/workspace/tree`、`/workspace/file`）。**两个 UI 消费同一条事件流**，不另建状态。
- `product/cli`：终端，同一条 SSE 的本地订阅者。工具行用 `product/summary.py` 生成摘要。
- `product/export.py`：会话 → markdown / JSON，纯函数，只读事件流，可离线重放。
- `frontend/`：React 19 + Vite + TS。构建产物由 FastAPI 托管（同源，不引入第二个服务）。
- 权限档位在输入框下方，三档（只读 / 询问 / 全自动）。档位跟着**这一轮**走
  （`POST /stream` 请求体里的 `permission`），不是服务端的全局配置：同一进程里
  两个会话可以一个只读分析、一个全自动重构。实际生效的档位落进 `turn/start`（D-028）。
- `world/adapter.py`：

```python
class WorldAdapter(Protocol):
    name: str
    def capabilities(self) -> list[ToolDefinition]: ...   # 设备能力转成工具
    def context(self) -> dict: ...                         # 注入 runtime context（房间/位置/在线状态）
```

Home / Mobile / Car 全部实现这个协议，**Agent Core 一行不改**。V1 只留协议 + 一个 fake adapter 用于测试。

### 10.1 SSE 帧必须带类型标签

```json
{"type": "agent/chunk", "data": {...}}
```

运行时事件（`runtime/events.py` 的 7 种）之间**没有共同判别字段**：`ChunkEmitted` 有 `chunk`、
`ToolStarted` 有 `tool_call_id`、`TurnFinished` 有 `reason`。早期实现直接序列化 payload，
前端只能靠形状猜类型——加一个字段就会静默错位。用 `envelope + type` 是正确的做法：
与 session 事件（D-013）保持同一套思路。

### 10.2 审批为什么只能轮询

审批是**带外通道**（D-018）：工具在等人类答复时，HTTP 请求不能一直挂着。
`/approvals` 可随时查询，SSE 流里不推审批事件。因此前端必须轮询，
且**轮询条件不能是"正在流式"**——刷新页面后 streaming 会重置为 false，
而后端那个 turn 可能正卡在审批上。正确条件是"有选中的会话"：
有流时 900ms，无流时 3s。这是实测踩出来的（固定 900ms 且在 `streaming` 为假时不轮询的版本，
刷新后审批会永久挂起直到 300s 超时）。

### 10.3 前端不重算业务语义

工具摘要（`lib/summary.ts`）与后端 `product/summary.py` 是**同一套规则的镜像**，
不各自发挥。代价是两处要一起改；收益是终端、导出、网页对同一件事说法一致。
真正的事实来源仍是 `tool/result` 的 `value` 字段（D-025），前端只负责排版。

---

## 11. 可观测性

| 需要 | 落点 |
|---|---|
| 结构化日志 | `observability/logging.py`，JSON lines，字段固定（session/turn/step/tool/duration） |
| 事件流 | session.jsonl 本身就是最完整的 trace，不需要另建 |
| 工具 trace | `tool/call` + `tool/result` 配对，含耗时与错误码 |
| Token / 成本 | `llm/meter.py` → `tokenUsage` 投影；usage 三字段互斥（input / cache_read / cache_write） |
| 延迟 | 每 step 记 `ttft_ms` / `total_ms`；每 tool 记 `duration_ms` |
| 决策归因 | `hook/invoked` + `approval/*` + `compaction/*` 都在日志里，回答"它为什么这么做" |

一条硬规则：**日志里的字段名一旦发布不改**。改就加新字段，否则历史会话的 trace 全都对不上。

---

## 12. 测试策略

| 层 | 内容 | 工具 |
|---|---|---|
| Unit | surface fold / inbox / schema / policy 判定 / token meter | pytest |
| Contract | LLM adapter 对 mock server 的 7 种 chunk 序列 | pytest + 本地 http server |
| Runtime | 一次 turn 的完整事件序列断言（不是断言"有回答"，是断言 seq 序列） | pytest + FakeLlm |
| Recovery | 在 N 个位置 kill 进程，重启后断言修复后的事件序列 | 子进程 + SIGKILL |
| Tool | 并发安全并行 / 顺序提交 / 审批拒绝 / 超时 / 坏参数 | pytest + FakeBackend |
| E2E | 真 provider 冒烟（可选，标记 `@pytest.mark.live`，不进默认 CI） | .env 凭据 |
| Layering | import 方向扫描 | AST 扫描 |

**核心断言方式**：`assert [e.type for e in events] == [...]`，用事件序列当快照。
这比断言最终文本稳定得多，也真正测到了 Runtime。

---

## 13. 明确不做（V1）

| 不做 | 原因 | 何时做 |
|---|---|---|
| 多用户 / 鉴权 / 配额 | 单机产品第一版 | Phase 20 |
| 分布式 / 消息队列 | 单进程 asyncio 足够；先定接口 | 有横向扩展需求时 |
| 热插拔插件 | Python 卸载不干净 | 不做 |
| 真沙箱（bwrap/容器） | 本机无 Docker 时不可用 | Phase 20 |
| Subagent 并行团队 | 需要稳定单 agent 后再加 | Phase 19 |
| 向量记忆 / RAG | 先做文件式项目记忆 | Phase 13 |
| 音频输入；对话里上传图片 | 图片链路已通（手机截图 / MCP 附图 → `ImageBlock` → 请求，D-045），但没有入口让用户在对话里传图，音频完全没有 | 有真实需求时 |
| Web UI 精细交互 | API 稳定后再做 | Phase 17 |

---

## 14. 术语对照

| DSH | 我们 | 备注 |
|---|---|---|
| Agent / ReactLoopAgent | `Agent` (runtime/agent.py) | 驱动 |
| Turn / Step | 同 | 不改名，概念已通用 |
| Surface | 可见面 / `fold_surface` | 模型看到的那部分 |
| Projection | 投影 | 从事件算出的只读视图 |
| Compaction | 压缩 | |
| Seam | 接缝 | 可替换边界 |
| Scope | 作用域 | 权限上浮的单位 |
| Preset / Bundle | 预设 / 装配包 | |

---

## 15. 实现现状（Phase 4–16）

这一节是**对账**：上文是设计，这里是代码里真实存在的东西。两者不一致时以本节为准，
并且应该立刻改上文——设计文档说谎比没有设计文档更糟。

### 15.1 实际依赖图（`tests/test_layering.py` 强制）

```
kernel ← llm ← session ← runtime ← product
kernel ← policy ← tools ← extensions
kernel ← execution ← tools
memory ──┐
extensions ─┴→ runtime.prompt（只为 ContextSource 协议）
```

三条守卫：`session` 不得 import `runtime`/`tools`；`runtime` 不得 import `extensions`/`memory`/`product`；
`tools` 不得 import `runtime`。违反即红，且扫描器自身有测试。

### 15.2 一次 turn 的真实事件序列

无工具调用：

```
user/message → turn/start → step/start → assistant/message → step/end → turn/end{completed}
```

有工具（2 个 step）：

```
user/message
turn/start
step/start
assistant/message                 ← 含 tool_call block
tool/call · tool/start            ← **先落盘**（durable flush）再执行
tool/result                       ← 成功 code=None / 失败带闭集码
step/end{finish=tool_calls}
step/start
assistant/message
step/end
turn/end{completed}
```

需要审批时，`approval/asked` 与 `approval/decided` 成对插在 `tool/start` 前后。

**取消**：`assistant/message{interrupted=true, finish=aborted}` 先落盘（半截内容），
再 `step/end{aborted}`、`turn/end{aborted, cancel_cause}`。

**步数用尽**：`turn/end{blocked}`——这不是错误，是"被预算挡住"，语义上与 `error` 分开。

### 15.3 关键契约（代码即契约）

```python
ToolDefinition(name, description, args_model, handler,
               danger, concurrency_safe=False, timeout_s, parameters)

ToolOutcome(content, is_error=False, code=None, value=None)   # 三态：成功/失败/（由 code 区分）

Decision(kind ∈ {allow, ask, deny}, reason, rule)             # 每次判定都可解释

ToolRun(tool_call_id, name, outcome, decision, duration_ms)   # 一次执行的完整账
```

`Policy.check()` 是**唯一**判定点：规则按顺序匹配、末条优先，没有匹配才落到 mode 默认。
`ASK` 在没有 approver 时一律变 `DENY`（fail-closed）。

### 15.4 与设计稿的偏离（以及为什么）

| 偏离 | 原因 |
|---|---|
| P10 只做预算裁剪，没做 LLM 摘要压缩 | 裁剪是无损可解释的；摘要失真需要真实长会话才能评估（D-019 / T-25） |
| Skill 自己实现 frontmatter 解析，不用 YAML | 为 6 个键引入依赖不值；半吊子 YAML 比明确的小格式更危险（D-021） |
| 工具参数用 pydantic 模型生成 schema | 手写 JSON Schema 校验必然漏（D-017） |
| Job 不持久化 | 进程内 asyncio；真正的恢复需要任务快照而非消息队列（D-022） |
| Connector 只做声明式 HTTP | OAuth/签名需要代码，硬塞进配置会让配置变成半吊子语言（D-023） |

### 15.5 明确未实现（不是遗漏）

`world/`（World Adapter）、subagent、fork、MCP resources/prompts、容器沙箱、
鉴权与配额、摘要压缩。逐条在 `DECISIONS.md`，含临时方案。

**`LocalExecution` 不是安全边界**：它只做路径监狱 + 超时 + 截断。把不可信的模型放进
真实机器上跑命令，靠的是 Permission（人看一眼），不是这一层。生产部署必须换容器后端（T-01）。
