# DeepSeek Harness 完整功能对照地图

> 用途：不是"读完了就完了"的科普文档，而是**逐条对照、逐条打勾的学习与实现清单**。
> 左列是 dsh 源码里真实存在的机制，右列是本仓库（Universal Agent）的真实状态。
> 所有路径与符号名都来自 `deepseek-harness-master/` 的真实源码，未做推测。
>
> 最后核实：2026-12-03（五路并行源码调查，覆盖 62 个顶层域 + core/llm/session 等子包）

---

## 0. 怎么读这份文件

### 优先级

| 标记 | 含义 | 处置 |
|---|---|---|
| **P0 内核** | 复刻 Universal Agent 必须逐符号对齐的机制 | 不做就不算"智能体做完" |
| **P1 能力** | 显著扩展能力，但不是循环本身 | 核心闭环后按序补 |
| **P2 产品** | UI、宿主、遥测、认证、发布 | 知道它存在即可，不用写 |

### 状态标记

| 标记 | 含义 |
|---|---|
| ✅ | 已实现 + 测试通过 |
| 🟡 | 部分实现（形状对了，机制不全） |
| 🔵 | 刚写了代码但状态文件未同步 / 仍在收尾 |
| ❌ | 未实现 |
| ⏭️ | 明确不做（产品层，与 Agent 设计无关） |

### 本仓库当前坐标

**Phase 1–13 全部 TESTED（369/369）；Phase 14 权限域刚起步。**

```
✅ 控制流    LLM → 工具 → 记忆 → 生命周期 → 持久化 → 取消 → 输入队列
🔵 权限域    三旋钮 / 审批审计 / scope / guard 已写代码，状态文件未同步
❌ 引擎补齐  projection 框架 / system prompt sections / fork / checkpoint policy
❌ 真实世界  fs / sandbox / shell / 文件工具
❌ 扩展      MCP / Skill / Subagent / PTC / Attachment
```

---

## 1. 全景：62 个顶层域

| 层 | dsh 顶层域 | 子包数 | 职责 | 优先级 | 我们 |
|---|---|---|---|---|---|
| **引擎内核** | `core` | 10 | Agent / loop / session / tools / system-prompt / scope | P0 | 🟡 |
| | `llm` | 9 | 适配器 / stream / usage / retry / token-meter | P0 | 🟡 |
| | `context` | 7 | AGENTS.md / 时间 / tmux / 会话引用 | P1 | 🟡 |
| **持久化** | `session` | 23 | JSONL/SQLite/zstd / 格式迁移 / 查询 | P0 | 🟡 |
| | `compaction` | 5 | 摘要 / 工具结果裁剪 / 图片 offload | P0 | 🟡 |
| | `spill` | 3 | 超大文本落盘 | P1 | ❌ |
| | `storage` | 4 | JSON/SQLite KV 域 | P1 | ❌ |
| | `fs` | 8 | 文件 seam + 本地 + sandbox + 模型工具 | P0 | ❌ |
| | `workspace` | 1 | 工作目录注册 | P1 | ❌ |
| | `session-query` | 4 | 会话检索 / FTS5 / 导出 | P1 | ❌ |
| **权限安全** | `interaction` | 6 | 权限预设 / 审批 / 用户提问 / 命令 | P0 | 🔵 |
| | `guard` | 2 | 重复提醒 / 超时（**不鉴权**） | P1 | 🟡 |
| | `sandbox` | 4 | 模式闭集 / 升级裁决 / 真实隔离 | P0 | 🔵 |
| | `client` (ui-*) | 多个 | 浏览器审批卡片 / 预设选择器 | P2 | ⏭️ |
| | `credentials` | 3 | 凭据引用 / 本地存储 / 授权 | P1 | ❌ |
| | `identity` | 1 | 匿名 user id（遥测） | P2 | ⏭️ |
| | `account` | 2 | 浏览器登录 / 认证选择 | P2 | ⏭️ |
| **扩展集成** | `extensions` | 6 | 动态 Cordis 包 / 推荐 | P1 | ❌ |
| | `mcp` | 4 | MCP client / manager / resources | P1 | ❌ |
| | `connector` | 9 | Linear/Notion/腾讯文档/飞书… | P2 | ⏭️ |
| | `skill` | 5 | skill registry / 文件发现 / skill 工具 | P1 | ❌ |
| | `acp` | 1 | ACP v1 stdio 协议 | P1 | ❌ |
| | `subagent` | 9 | 派生 / 取消 / 结算 / 控制 | P1 | ❌ |
| | `team` | 2 | 共享任务板 | P1 | ❌ |
| | `ptc-runtime` | 2 | 程序化工具调用执行器 | P1 | ❌ |
| | `api` | 10 | Client↔Host Remote | P2 | ⏭️ |
| | `sdk` | 3 | stdio JSON-RPC 协议 | P1 | ❌ |
| | `deliverables` | 3 | 交付文件声明 / 变更记录 | P2 | ⏭️ |
| | `attachment` | 2 | 不可变二进制附件 seam | P1 | ❌ |
| **产品编排** | `workflow` | 3 | JS 编排脚本扇出 subagent | P1 | ❌ |
| | `schedule` | 2 | RFC 5545 定时任务 | P1 | ❌ |
| | `jobs` | 3 | 后台任务 | P1 | ❌ |
| | `goal` | 4 | 会话目标 | P1 | ❌ |
| | `plan` | 1 | plan 协作态 | P1 | ❌ |
| | `todo` | 1 | `todo_write` | P1 | ❌ |
| | `terminal` | 2 | 持久 PTY | P1 | ❌ |
| | `shell` | 6 | 命令执行 seam + bash/pwsh | P0 | ❌ |
| | `subprocess` | 3 | 子进程 + 凭据过滤 | P1 | ❌ |
| | `ssh` | 5 | 远程执行 | P2 | ⏭️ |
| | `browser-use` / `computer-use` | 2 | provider 排他注册 | P2 | ⏭️ |
| | `telemetry` / `feedback` | 3 | 上报 / 反馈（**不进模型输入**） | P2 | ⏭️ |
| | `settings` / `preset` | 4 | UI 配置 / persona | P2 | ⏭️ |
| | `lsp` / `document` | 5 | 代码导航 / Office | P2 | ⏭️ |
| **工程基建** | `boot` / `host` / `bundle` | 多个 | Profile 装配 / Web 宿主 | P2 | ⏭️ |
| | `util` / `test-support` / `typert` | 多个 | 无服务原语 / 测试 / RPC 类型 | P2 | ⏭️ |
| **应用** | `apps/*` | 6 | CLI / Web / Electron / 发布 | P2 | ⏭️ |

> **一个重要的认知**：CLI 只是薄启动器。`dsh` 真正的 Agent 能力**全部来自挂载的工具插件**
> （`bash`、`todo_write`、`workflow`、`subagent`…），不在 CLI 里。
> 所以"复刻 dsh"≠"复刻 CLI 命令"，而是"复刻那些让插件能安全挂载的 seam"。

---

## 2. P0 内核：逐条对照

### 2.1 Session 与投影

源码：`packages/core/session/src/`（index.ts 1221 行）、`packages/session/session-projection/src/`

| dsh 机制 | 真实符号 / 事件 | 我们 | 差距 |
|---|---|---|---|
| append-only 日志 | `Session.append(type, data, opts)`，seq 从 0 连续，data 必须 lossless JSON | ✅ | — |
| Surface 投影 | `foldSurface()`，`SurfaceOp = 'append' \| {op:'replace',startSeq,endSeq}` | ✅ | — |
| 只有 5 类事件能进 surface | system/developer/user/assistant/message, tool/result | ✅ | 我们更宽松 |
| `sourceEventSeqs` 必须覆盖全部被遮蔽节点 | 替换事务的硬校验 | 🟡 | 我们记录但未强制校验覆盖率 |
| `deriveMessages()` 按 generation 缓存 | 冻结消息、失效缓存 | ✅ | 我们每次重算（正确但慢） |
| **28 个 client-visible projection key** | `inbox`、`modelSelection`、`tokenUsage`、`contextPressure`、`permissions`、`goal`、`plan`、`todos`、`subagent*`… | 🔵 | **我们只有少数几个手写投影**，没有注册框架 |
| host-only 投影 | `turnBoundary`、`systemSections`、`llmRetry`、`timeContext`… | ❌ | 无 |
| 投影快照水位 | `asOfSeq` / `SessionSeqCursor` / `restoreFloor()` | ❌ | 我们每次全量重扫 |
| fork seed | `buildForkSeed()` → `session/end-seed` + `turn/end{forked}` | ❌ | 无 fork |

**关键不变量（最容易踩坑）**：
- seq 是 replace 区间的**地址**，断号 = 遮蔽错位 = 静默吞对话
- 任何"每次写入 +1"的计数器，恢复时必须能从日志重算（Phase 12 的 `surface_generation`）
- 未知事件 fail-closed，除非标 `ignorable`

**我们缺的 `forked`**：dsh 的 `TurnEndReason` 有 **7** 个：
`completed` / `aborted` / `blocked` / `error` / `max-tokens` / `interrupted` / `forked`。
我们有 7 个但组成不同：多了 `max-steps`（dsh 没有上限），少了 `forked`。

---

### 2.2 LLM 协议

源码：`packages/llm/llm/src/index.ts`

| dsh 机制 | 真实符号 | 我们 | 差距 |
|---|---|---|---|
| **只有 `stream()`，没有 `chat()`** | `abstract LlmAdapter.stream(options): AsyncIterable<StreamChunk>` | 🟡 | 我们以 `chat()` 为主接口，stream 藏在内部 |
| 7 种 StreamChunk | `block-start` / `text-delta` / `reasoning-delta` / `tool-call-delta` / `block-end` / `usage` / `finish` | ❌ | 我们只有累积后的完整回复 |
| 5 种 FinishReason | `stop` / `tool-calls` / `max-tokens` / `aborted` / `error` | 🟡 | 我们用字符串 + `classify_finish` |
| usage 计数互斥 | input / cacheRead / cacheWrite 不重叠 | ✅ | Phase 8.5 已对齐 |
| **usage 必须先于 finish** | `BlockAssembler` 取最后一条 usage | 🟡 | 我们一次拿到，天然满足但无协议保证 |
| `prepareCall()` 冻结配置代 | 请求期间模型切换不影响在途调用 | ❌ | 无 |
| retry 是**事件** | `llm/retry` → 退避 → `llm/retry-started` | 🟡 | 我们是内存重试，不进日志 |
| `max-tokens` 时丢弃未闭合 tool-call | `BlockAssembler` line 135-149 | ❌ | 无 |
| token-meter 4 个投影 | `tokenUsage` / `contextPressure` / `contextBreakdown` / `tokenMeasurement` | 🟡 | 我们有单个 TokenMeter，无投影注册 |

**最大的形状差异**：dsh 是"流是一等公民，完整消息是流折叠的结果"；我们是"完整消息是一等公民，流只是传输优化"。
这决定了很多下游设计——比如 dsh 能保留半截输出（`assistant/message{interrupted:true}`），我们不能。

---

### 2.3 工具系统

源码：`packages/core/tools/src/pipeline.ts`（876 行）、`batch.ts`、`contracts.ts`

| dsh 机制 | 真实符号 | 我们 | 差距 |
|---|---|---|---|
| 四阶段 | `createExecution` → `prepare` → `dispatch` → `complete` | 🟡 | 我们是三段 prepare→dispatch→complete，缺独立的 create/快照阶段 |
| `ToolStep.capture()` | 每 step 冻结可用工具集 | ❌ | 无 |
| `isConcurrencySafe()` 仅严格 `true` 并行 | fail-closed | ✅ | — |
| 结果按模型顺序提交 | `commitReady()` | ✅ | — |
| 决策类型 | `PreToolDecision` = allow / deny / cancel / ask | ✅ | — |
| `PostToolDecision` | accept(content) / accept(value) / block | ✅ | — |
| 错误码 | `UNKNOWN_TOOL` / `INVALID_TOOL_OUTPUT` / `ABORTED_BEFORE_DISPATCH` / `APPROVAL_*` | 🟡 | 我们部分有 |
| `additionalContexts` | 工具结果可附带额外上下文 | ❌ | 无 |
| `concludesTurn` | 工具可声明"这一步就结束" | ❌ | 无 |
| abort 时合成 synthetic result | 未启动的调用补 `tool/result` | ✅ | Phase 13 三分类 |
| `tools/result` 是 emit 事件 | 冻结 exec 后通知观察者 | ❌ | 无事件总线 |

---

### 2.4 Agent Loop

源码：`packages/core/agent-loop/src/agent.ts`（726 行）

| dsh 机制 | 我们 | 差距 |
|---|---|---|
| `turn()` 外层驱动 + `step()` 内层一次调用 | ✅ | — |
| 7 种 TurnEndReason | 🟡 | 多 `max-steps`，少 `forked` |
| `max-tokens` sticky | ✅ | — |
| Inbox `next-turn` / `next-step` + claim/return | ✅ | — |
| `agent/inbox/spliced` 可回放 | ✅ | — |
| `wakeDriver` / `whenIdle` / maintenance phase | ❌ | 我们同步阻塞，无 driver 状态机 |
| 12 个 agent 事件（status / error / assistant-stream / turn-stopping / request-error…） | 🟡 | 我们有生命周期事件，无 hook 事件 |
| `agent/request` waterfall 可改请求配置 | ❌ | 无 |
| `agent/request-error` 可做 overflow 恢复 | ❌ | 无（压缩只靠 pre-step pressure） |

---

### 2.5 System Prompt 与 Context

源码：`packages/core/system-prompt/src/index.ts`（866 行）

| dsh 机制 | 我们 | 差距 |
|---|---|---|
| 有序 sections + `SECTION_ORDERS` | 🟡 | 我们只有一个字符串 |
| **`system/message` 增量入院** | ❌ | 我们每次重建 system |
| `needsRebuild` 在压缩后置位 | ❌ | 无 |
| `{{variable}}` 严格插值，未解析就抛错 | ❌ | 无 |
| runtime context 快照投影 | ❌ | 我们把 runtime_notes 放消息尾部 |
| AGENTS.md / CLAUDE.md 分层加载 | ❌ | 无（Memory T0 是另一条路） |

> **这一块我们最薄**。dsh 的 system prompt 不是"一句提示词"，而是一个有版本号、能增量更新、
> 能在压缩后自动重建的动态文档。这也是"前缀缓存稳定"的真正基础。

---

## 3. 持久化、压缩、崩溃

| dsh 机制 | 真实符号 | 我们 | 差距 |
|---|---|---|---|
| JSONL + zstd 帧拼接 | `ZSTD_MAGIC`、`scanZstdFrames()` | 🟡 | 我们纯 JSONL，不压缩 |
| 格式世代 v0→v4 迁移链 | `session.vN.jsonl`、`createSessionFormatChain()` | ❌ | 只有 format_version=1 |
| SQLite 后端 + Segment 共享 | `codec` 0/1/254/255 | ❌ | 无 |
| 每批 fsync + 写失败回滚 | ✅ | ✅ | — |
| torn tail 丢弃 + 物理截断 | ✅ | ✅ | — |
| 崩溃补 `TOOL_NOT_STARTED` / `TOOL_OUTCOME_UNKNOWN` | ✅ | ✅ | — |
| `session-checkpoint-policy` 三处强制 flush | `llm/stream` 前 / 顶层 `tools/execute` 前 / `agent/pre-step` | ❌ | 我们每事件 fsync，更强但更慢 |
| 压缩 3 策略 | summary / tool-result-pruner / image-offload | 🟡 | 只有 summary |
| 压缩 2 触发器 | pressure + context-overflow | 🟡 | 只有 pressure |
| 压缩事务 | `compaction/start` → `summary` → `user/message{replace}` → `end` | ✅ | — |
| 影子价格协议 | `sourceEventSeqs` 由紧邻前一条 metering 事件给出 | 🟡 | 我们有摘要但无 shadow price 计费 |
| `session/end-seed` + fork lineage | ❌ | 无 fork |

---

## 4. 权限与安全（Phase 14 正在做）

源码：`packages/interaction/permission-presets/`、`user-approval/`、`packages/sandbox/`、`packages/core/scope/`

| dsh 机制 | 真实符号 | 我们 | 差距 |
|---|---|---|---|
| 三旋钮 | `permission/preset` / `sandbox/mode` / `approval/policy` | 🔵 | 刚实现 |
| 预设 → 旋钮 bundle | `workspace-write → (workspace-write, ask)` | 🔵 | 刚实现，表对齐 |
| `custom` 是推导态，不是切换目标 | `CUSTOM_PRESET` | 🔵 | 刚实现 |
| 审批配对审计 | `approval/asked` + `approval/decided` 同 id | 🔵 | 刚实现 |
| outcome 闭集 | allowed-once / rejected / cancelled / unavailable | 🔵 | 刚实现 |
| `unavailable` fail-closed | ✅ | 🔵 | 刚实现 |
| scope 分层审批路由 | `scopeTarget()` 事件向上流，不向下 | 🔵 | 刚实现简化版 |
| sandbox 升级阶梯 | `WIDER_MODES` + `approveEscalation()` | ❌ | 无 |
| **真实文件隔离** | `bwrap` / Landlock / Seatbelt / Windows ACL | ❌ | 我们只有路径字符串检查 |
| `fs-sandbox` 拦截所有变更操作 | `FS_SANDBOX_DENIED` | ❌ | 因为我们还没有文件工具 |
| `read-only` 模式下 action card 的 `writes` 被拒 | ❌ | 无 UI |
| `guard` 与 sandbox 的职责分离 | guard 只提醒/超时，**不鉴权** | 🟡 | 我们混用了 guard 一词 |

> **dsh 自己承认的边界**（`SAFETY.md`）：sandbox / 审批 / 权限只能降低风险，不能保证隔离，
> 不应作为唯一安全控制。Windows ACL 后端明确写着"只限制写，不限制读/网络/进程"。

---

## 5. P1 扩展能力（对照组）

| 能力 | dsh 的机制要点 | 我们 | 学到什么 |
|---|---|---|---|
| **Skill** | `ctx.skills.registerProvider` + rank + `skill` 加载工具 + `<skill_content>` | ❌ | 最小扩展形态：可复用指令，不是代码插件 |
| **MCP** | `mcp__<server>__<tool>` 命名 + 两阶段 generation swap + `tools/list` 失败保留上一代 | ❌ | "刷新失败不能让工具集消失"这条很重要 |
| **Subagent** | `SubagentProvider` / `startActivation` / `cancel({kind:'parent'})` / `stopReason` 从子日志推导 | ❌ | 我们 Phase 13 的 `CancelCause.PARENT` 就是为它准备的 |
| **Fork** | seed = 父日志到最后一个 `turn/end` 的前缀 + 补 `turn/end{forked}` | ❌ | 与持久化强耦合 |
| **PTC** | 只暴露 `run_code`，生成 TS SDK；子调用仍走完整流水线 | ❌ | 一次往返完成多步，中间结果不进上下文 |
| **Attachment** | content-addressed `sha256:<digest>` + 图片规范化 | ❌ | 多模态是独立 seam，不塞进 message |
| **fs** | `fs/write-intent` / `fs/observed` + version 守卫 | ❌ | 写之前必须观察，防覆盖 |
| **shell** | 前台 await / 后台 handle + 凭据 scrubbed | ❌ | 长命令的生命周期管理 |
| **Session query** | FTS5 + 内存补中断 turn + 有界窗口 | ❌ | 冷读不改盘 |

---

## 6. P2 产品层：知道即可

以下**不需要写**，但要知道它们是插件而不是引擎：

- `apps/cli` 的 `dsh <profile>` / `dsh web` / `dsh plugin` 只是启动器与包管理
- `/goal`、`/plan`、`/feedback`、`/permission` 是人类斜杠命令，不消耗模型轮次
- `schedule_*` / `job_*` / `workflow` / `todo_write` 是**模型工具**，不是循环的一部分
- `packages/host`、`api`、`client/ui-*`、`connector/*`、`desktop*` 全是 UI/宿主/认证
- `goal` / `plan` / `todo` 有价值的设计点是"**状态存进日志投影，重启能恢复**"——这条可借鉴

---

## 7. 我们与 dsh 的总账

| 维度 | dsh | 我们 | 判断 |
|---|---|---|---|
| 控制流形状 | turn/step + 7 结束原因 | 同构 + max-steps | ✅ 已对齐 |
| 日志即事实层 | append-only + surface replace + 投影 | 同构 | ✅ 已对齐 |
| 恢复语义 | torn tail + 两类中止 + interrupted | 同构 | ✅ 已对齐 |
| 工具策略 | 四阶段 + 5 决策 + 顺序提交 | 三段 + 4 决策 | 🟡 可接受 |
| LLM 协议 | stream 一等 + 7 chunk 型 | chat 一等 + 内部 stream | 🟡 形状不同 |
| 权限 | 三旋钮 + 配对审计 + 真实 sandbox | 三旋钮 + 审计（刚做） | 🔵 收尾中 |
| 投影框架 | 28 key + 注册 + 水位 | 手写少数几个 | ❌ 主要缺口 |
| System prompt | 有序 section + 增量入院 | 单字符串 | ❌ 主要缺口 |
| 文件能力 | fs seam + sandbox + 工具 | 无 | ❌ 下一阶段 |
| 扩展 | MCP / Skill / Subagent / PTC | 无 | ❌ 更后面 |
| 持久化 | zstd + SQLite + v0-v4 + fork | 纯 JSONL v1 | 🟡 教学够用 |

---

## 8. 推荐学习 / 实现顺序

按你定的原则"先把智能体做完，再考虑 World Adapter"：

### 最近（收尾 Phase 14）
1. 权限域：把已写的 `permission.py` / `approval.py` / `scope.py` / `guards.py` 跑通状态同步
2. 补 sandbox 升级阶梯 `WIDER_MODES`（主键在 dsh 是安全核心）
3. 补 `command`/`permission` 的用户入口

### 下一步：把"引擎形状"补齐（Phase 15）
4. **投影注册框架**——这是 28 个 key 的地基，不补就永远在手写 fold
5. **System prompt sections + `system/message` 增量入院**——前缀缓存的真正基础
6. LLM StreamChunk 7 型 + `usage` 先于 `finish` 的协议保证
7. `session-checkpoint-policy` 与 fork seed

### 再下一步：真实世界（Phase 16）
8. `fs` seam + `fs-local` + `fs-sandbox` + `tool-fs`（read/write/edit/patch）
9. `shell` seam + bash 工具 + 前台/后台 handle
10. 此时权限从"字符串检查"升级为真正的执行约束

### 然后：扩展（Phase 17–18）
11. Skill registry → `tool-skill`
12. MCP client（stdio + HTTP）+ 工具名限定 + generation swap
13. Subagent（派生 / 取消 / 结算）+ fork
14. PTC `run_code` + SDK 生成

### 最后
15. World Adapter（Home / Mobile / IoT）← 用户此前指定的方向
16. Memory T2/T3 + 权限域隔离（设备接入时才有真实需求）

---

## 9. 使用约定

- 每次推进前读本文件的对应行，把状态从 🔵/❌ 改成 ✅，并写明测试数
- 发现 dsh 的真实机制与本文件不符时，**改本文件**，不要凭记忆改代码
- 标 ⏭️ 的域如果以后要做，需要先把它从 P2 提升，并写进 DECISIONS.md
- 本文件与 `PROJECT_STATE.md` 的分工：这里记"dsh 全貌与对照"，那里记"我们做到哪了"
