# LEARNING_LOG

> 学习日志：记录"为什么"，目标是最终能自己解释 Agent Runtime。每条都要能回答教学六问。

- 最后更新：2026-12-02（Phase 11：turn 生命周期）

## 2026-12-01 — Phase 0：源码分析

### 入口与插件内核

- **学到**：Harness 的入口不是直接启动 Agent，而是先启动一个 Cordis 插件图。`dsh` 命令 → `bin.ts` → `profile-boot.ts` → `app-boot.ts` 的 `boot()` → 挂载插件树。根 `cordis.yml` 是空的 `[]`，所有能力（包括 agent-loop）都由配置层叠加进来，且 `agent-loop` 被列为启动必需条目。
- **为什么重要**：这解释了"Everything is a plugin"不是口号——连 Agent Loop 本身都是可替换插件。对我们的启示：Core 的可替换性来自"接口与实现分离"，不是来自复杂的插件框架。第一阶段我们用简单接口模拟这个性质，不引入 Cordis 式插件系统。

### Agent vs Agent Loop

- **学到**：`packages/core/agent` 只定义句柄和注册表（`AgentRegistry` 跟踪活着的 agent），创建委托给 `AgentFactory`；`packages/core/agent-loop` 才是默认驱动器 `ReactLoopAgent`。Agent 与 Session 严格一对一，共享 `SessionId`。
- **为什么重要**：这是"接口/实现分离"的教科书案例。如果混在一起，就无法替换循环策略。我们第一阶段可以先合并（一个简单的 Agent 类里跑循环），但要清楚这是我们主动做的简化，且要在代码里留出边界。

### Agent Loop 的本质

- **学到**：`kick()` 是 `while (await turn()) {}`；`turn()` 里 `while(true)` 逐 step；`step()` 里 `while(true)` 做 prepareRequest → 流式 LLM → 落 assistant/message → 抽 tool-call → 执行工具 → 回填 inbox → 再跑模型。Turn/Step 不是对象，是序号 + 事件。
- **为什么重要**：循环的核心不是"重复请求"，而是"每次继续时模型看到的信息变了"（上一轮工具结果成为新上下文）。这是理解 Tool Calling 的关键。如果删掉循环，Agent 就退化成一次性问答。

### Tool 系统是流水线，不是函数列表

- **学到**：`tool/call → pre-execute（waterfall，可 ask/guard/deny）→ execute（waterfall，可包装超时）→ post-execute → tool/result` 写回 Session。waterfall 是洋葱式 `next()` 链，不调用 `next()` 即否决。并发仅对 `isConcurrencySafe === true` 的工具开放，其余排他。
- **为什么重要**：官方一句话——Agent 的风险不在回答对错，而在模型能否把回答变成不可逆的真实动作。把策略放在工具管线里，才能统一处理权限/审计/失败。我们第一阶段要保留"统一 execute 入口 + 统一结果结构"，否则以后加权限要改得到处都是。

### Session / Context / Memory 的边界（最反直觉的一条）

- **学到**：Session 是 append-only 事实日志，messages 由 `deriveMessages()` 从日志派生；"模型可见即已记录"。Context 不是独立模块，散落在 system-prompt / runtime-context / agent.inject() / packages/context 里。Memory **没有内置模块**——只是 Session 历史 + 上下文注入 + 跨会话引用 + 持久化的综合效果。
- **为什么重要**：多数人以为 Memory 是一个数据库表，Harness 告诉我们它是副产品。这直接影响我们后续要不要做独立 Memory 模块（已列为 D006 待决策）。Context 与 Memory 的区别：Context 是"此刻模型需要知道什么"，Memory 是"过去发生过什么且能被再次取用"。

### 核心 vs 外围

- **核心五件套**：LLM 适配器接口、Agent Loop、Tool 注册表+执行管线、Session 日志、Prompt/Schema 组装。
- **外围**：Cordis/插件图、Profile/Bundle/Patch、沙箱/审批/凭据/遥测、Web UI/Electron/SDK/ACP、Subagent、MCP、持久化格式迁移。
- **判断标准**：缺了它 Agent 是否还成其为 Agent？缺了外围，Agent 仍能跑；缺了核心五件套，就不能。

## 2026-12-01 — Phase 1+2：第一个能跑的循环

### 教学六问（Agent Loop / Tool Runtime）

1. **解决什么问题**：让模型不只是回答问题，而是能请求执行动作，并把动作结果纳入下一次推理。
2. **为什么需要**：一次性的模型调用看不到工具结果；没有循环，工具返回的数据无法影响最终回答。
3. **Harness 怎么做**：`ReactLoopAgent.step()` —— LLM 流 → assistant/message → tool-call → `tools.execute()` → tool/result → 下一 step。
4. **我们的不同**：Harness 是事件日志 + waterfall + 持久化，我们是 list[Message] + 直接函数调用 + 无持久化。
5. **为什么简化**：教学优先；先让"消息如何流转"肉眼可见，再叠加工程复杂度。
6. **删掉会怎样**：Tool result 回不到模型，Agent 退化为"只会说不会做"的聊天框。

### 抄代码时要看懂的三个点

- `Message` 有 `tool_calls` 和 `tool_call_id` 两个字段：前者是模型"请求"工具，后者是工具"回答"哪个请求。这是 Tool Calling 的数据形状。
- `Agent.run()` 的 for 循环里，`tools.execute()` 后没有 `return`，而是继续下一轮——这就是 ReAct 闭环的全部秘密。
- `ToolExecutor.execute()` 把异常包成 `ToolResult(is_error=True)`：错误也是一种"结果"，必须回到模型，让模型自己决定重试还是解释。

### 实现状态诚实说明

- 当前 LLM 是规则驱动的 MockLLM：它验证了循环结构，但没有验证真实模型能否正确产出 tool_call。
- 因此状态是 TESTED，不是 VERIFIED。等接真实 provider 后才有资格升级。

## 2026-12-02 — Phase 3：Context

### 教学六问（Context 模块）

1. **解决什么问题**：把"模型这一步看到什么"从循环里的一行临时拼接，变成显式的、可检验的对象。
2. **为什么需要**：因为**记录**和**视图**的生命周期不同。记录（Session）持续累积、不应被改写；视图（Context）每步重新组装，可以塞入此刻才知道的信息。混在一起就无法解释"为什么历史不能改"和"为什么能加临时提示"。
3. **Harness 怎么做**：`SystemPrompt.assemble()` 产出 `PromptAssembly`（sections/tools/variables），`runtime-context.ts` 把运行时事实投影成 `user/message` 事件，`agent.inject()` 注入。Context 不是一个模块，是多个机制的合成效果。
4. **我们的不同**：收拢成一个 `ContextBuilder.build()`，返回 `Context(messages, tools)`；没有 section 排序、变量、token 预算。
5. **为什么简化**：教学优先——先让"视图 vs 记录"这条线肉眼可见，再谈复杂的组装规则。
6. **删掉会怎样**：退回 Session 混装 system/历史/工具描述；下一步学 Session 事件日志和 Memory 时无从下手。

### 关键区分（抄代码时要看懂）

- **Session 是记录**：`[user, assistant, tool, ...]`，只有"发生过的事"，没有 system，没有临时提示。
- **Context 是视图**：`[system, runtime_notes..., session...] + tools`，每次 `build()` 重新生成，不写回 Session。
- 测试 `test_build_does_not_mutate_session` 守住了这条边界：如果你在 build 里偷偷改了 session，测试会红。
- 运行时提示放在 system 之后、历史之前——这样"最后一条是 tool 结果"的位置不变，MockLLM 的判断逻辑不受影响。这是一个刻意的位置选择。

### 状态诚实说明

仍然是 TESTED 不是 VERIFIED：LLM 还是 mock。Context 的结构正确性已验证，但真实模型在这种消息布局下的表现还没验证。

## 2026-12-02 — 用户质疑："DeepSeek 的 Context 就这么简单？是不是省略了？"

### 结论：质疑成立，我确实省略了三项重要机制

用户敏锐地指出我讲的 Context 太简单。核实真实源码后确认三项都真实存在，详见 ARCHITECTURE.md 第 7 节。

### 学到的三件事

1. **前缀缓存不是显式 `cache_control`，而是"字节稳定的前缀 + 服务端隐式 KV cache"**。
   - 有意思的反直觉点：Harness 的 `llm-deepseek/serialize.ts` 里根本没有 `cache_control` 字段。它靠的是 append-only 日志 + `request/header` 快照 + `startsSeries` 边界 + `in-history` system 追加，让每一步请求的字节前缀尽量不变。
   - 有端到端测试 `request-cache.e2e.ts` 断言 `usage.cacheReadTokens > 0` 证明命中。
   - 教训：别把"某框架有缓存"直接脑补成"它写了 cache_control"。要查请求体序列化代码。

2. **上下文压缩是完整的事务系统，不是"截掉前 N 条消息"**。
   - `compaction/summary` + `surfaceOp: replace` 遮蔽旧区间——**原事件留在日志里，只从模型视图消失**。这就是"可回放"和"可压缩"能同时成立的原因。
   - 压缩触发是 token 压力（默认 80% 窗口）或上下文溢出错误，不是固定消息条数。
   - summary 调用本身复用会话前缀来保住 KV cache——两个机制是咬合的，不是独立的。

3. **token 预算不改动 `assemble()`，而是作为副作用驱动压缩**。
   - `token-meter` 用 4 chars/token 的固定启发式（不是精确 tokenizer）。
   - 它在 `agent/pre-step` 上监听到压力后触发 compaction，然后 surface 被 replace、system head 重建、开启新 request series。
   - 教训："上下文管理"不是一个模块，是 meter + compaction + loop 三者协作的涌现效果。

### 我的教学失误

之前文档里只写"收拢成最小 build()、没有 section 排序/变量/token 预算"，**没有明确指出前缀缓存和 compaction 被整体省略**。用户不追问，我就会让"Harness 的 Context 就这么简单"这个错误印象留在他脑子里。已修正 ARCHITECTURE.md，明确写"以第 7 节为准"。

### 为什么仍然按原顺序推进（不现在就补）

- 三项机制都建立在 append-only 日志 + surface 投影之上，那是 Phase 4 的内容。
- 没有 Session 事件日志就做 compaction，等于没有日志结构却想做 replace 遮蔽。
- 顺序：Phase 4 Session（事件日志 + deriveMessages）→ 之后才有资格谈 compaction 和缓存。
- 接真实 LLM 后缓存命中才可观测（mock 没有 usage 字段）。

## 2026-12-02 — Phase 4：Session 事件日志 + 投影（完整工程版开始）

### 教学六问（Session 模块）

1. **解决什么问题**：list[Message] 既是记录又是视图。一旦想压缩历史就得"改写过去"，replay/resume/审计全部失去依据。
2. **为什么需要**：Harness 的洞察是"模型可见即已记录"——每次发给模型的请求都必须能从日志重建。前提是日志本身 append-only，视图是投影。
3. **Harness 怎么做**：`SessionEvent` 只追加；`deriveMessages()` 从日志投影；压缩通过 `surfaceOp: {op:'replace', startSeq, endSeq}` 遮蔽区间，不删事件（`commitCompactionBody()` 写 compaction/summary + replace）。
4. **我们的实现**：`agent/session.py`——`SessionEvent`（frozen dataclass，数据层面保证不可变）+ `Session.append_*()` 唯一写入口 + `ReplaceOp` + `derive_messages()`。
5. **对应关系**：`tool/call` 与 `tool/result` 分开记录（执行事实 vs 结算事实），tool/call 不进模型视图——与 Harness 一致。
6. **删掉会怎样**：退回"记录即视图"的混装状态，Phase 6/7 的 token-meter 和 compaction 全部没有地基。

### 实现过程中被测试抓出的两个真实 bug（这就是测试的价值）

1. **摘要没有出现在被替换区间的起点**：起点 seq 被遮蔽后 `continue` 直接跳过，插摘要的逻辑写在了跳过之后。修复：先检查"本 seq 是否是某 replace 的起点"，再处理遮蔽。Harness 的投影顺序同理：surface 计算必须先于可见性过滤。
2. **嵌套压缩时同起点多次 replace**：`setdefault` 保留了旧摘要。正确语义是 append-only 日志中**后写的指令接管**（最新 replace 生效），改为覆盖。

### 抄代码时要看懂的三个点

- `SessionEvent` 是 **frozen dataclass**：追加之后改不了，append-only 不是靠自觉，是靠数据结构保证。
- `derive_messages()` 是**纯投影**：不改日志、可重复调用、结果一致（测试守住了）。这就是 replay/审计的依据。
- 压缩 = `append_summary_with_replace()`：日志长度只增不减，"删掉"只发生在投影里。`main.py` 第 ③ 段演示了这一点：投影里第一轮消失了，日志里 seq 0-4 原样躺着。

### 状态诚实说明

Phase 4 是 TESTED（25/25），不是 VERIFIED。压缩触发器（何时该压缩）还没有——那需要 token-meter（Phase 6）。

## 2026-12-02 — Phase 5：request/header 与 series（前缀缓存的地基）

### 教学六问（request 模块）

1. **解决什么问题**：让"这次请求是在什么配置/工具集下构造的"变成可从日志重建的事实，而不是靠记忆或运行时变量。
2. **为什么需要**：前缀缓存能命中的唯一条件是**相邻请求的字节前缀相同**。要把这件事做成可验证、可调试、可回放的，就必须有 header 快照 + series 边界。
3. **Harness 怎么做**：`request-header.ts` 的 `canonicalHeader()` / `headerEquals()` / `foldRequestHeader()`；`agent.ts buildRequest()` 只在首次、变化、series 重置时 append `request/header`，并标 reason。
4. **我们的实现**：`agent/request.py` 三个纯函数 + `Session.append_request_header()` 增量折叠；`Agent._record_request_header()` 在每次 LLM 调用前执行。
5. **与 Harness 的区别**：Harness 的 system 是日志里的 `system/message`；我们的 system 由 ContextBuilder 注入消息头部，所以额外记 `system_prompt_hash`，变化时重置 series。Harness 的 startsSeries 由调用方传；我们显式化为"header 变 / system 变 / surface 变"三条。
6. **删掉会怎样**：缓存命中率无法解释，也无法诊断"为什么这轮突然变慢/变贵"；压缩之后更无法知道前缀域是否失效。

### 三个关键认知

- **header 里没有 system，这是故意的**。Harness 源码写 `system?: never`——system 属于"模型看到什么"（消息），不属于"怎么调模型"（配置）。把两者混进 header，就无法区分"改提示词"和"改采样参数"这两种完全不同的变更。
- **header 不变就不写日志**。这是 Harness `request-freeze` 测试守住的行为。日志是事实记录，不是心跳；每个 step 都写一条 header 只会制造噪音，还会让人误以为配置一直在变。
- **series ≠ turn**。一个 Turn 内可能多个 step，但只要 header/系统提示/视图没变，它们同属一个 series，前缀可以复用。反过来，压缩一次（surface 变了），即使 header 一字未改，也必须开新 series。

### 实测数据（main.py 第 ③ 段）

- 工具循环第 1 次调用 4 条消息，第 2 次 6 条；共享前缀 4 条 = 上一次请求的全部消息。
- 这说明"旧消息字节不变、只有尾部增长"——KV cache 命中的真实条件。
- 反过来说：**append-only 不只是为了审计，它是缓存命中率的前提**。就地改一条旧消息，后面全部失效。

### 状态诚实说明

Phase 5 是 TESTED，不是 VERIFIED：我们用 `prefix_fingerprint` 做了**本地**前缀一致性验证，但没有真实 provider 的 `usage.cacheReadTokens` 可以对照。真正的验证要等 Phase 8 接真实 LLM。

## 2026-12-02 — Phase 6：token-meter（估算 + usage 锚点 + 增量）

### 教学六问（token-meter）

1. **解决什么问题**：在发出下一次请求之前，知道它大概有多大、离上下文窗口还有多远。
2. **为什么需要**：这是压缩的触发依据。没有它，压缩只能靠"消息条数"拍脑袋，而真实约束是 token。
3. **Harness 怎么做**：`estimate.ts` 固定密度启发式；`surface-fold.ts` 逐节点 plan/commit 定价；
   `measure()` 用最近一次 provider usage 当 baseline，只对锚点之后的 surface 变化做有符号估算。
4. **我们的实现**：`agent/token_meter.py`，同样三件事：估算常量、surface 折叠、锚点/增量测量。
5. **与 Harness 的差异**：没有 image/file 块，所以没有 route 视觉定价与 image offload；
   system 由 ContextBuilder 注入，breakdown 的 system 部分改为对传入提示词计价；
   turn-usage 需要 turn/step 边界事件，延后到 turn/step 分离阶段。
6. **删掉会怎样**：Phase 7 的压缩触发失去依据；上下文超限只能等 provider 报错才知道。

### 核心认知：为什么必须"锚点 + 增量"

- **纯启发式会漂**：4 字符/token 对中文和 JSON schema 系统性低估（Harness 文档明确承认），
  累计几万 token 后，"还剩多少窗口"完全失真。
- **纯 usage 会滞后**：usage 是上一次请求的**事后**结果。压缩刚发生、历史刚被遮蔽时，
  下一次请求还没发，手上没有任何新数字。
- **混合**：`total = max(0, usage_anchor + heuristic_delta_since_anchor)`。
  压缩一发生 surface 立刻变小，delta 为负，total 立刻下降——不用等 provider。

### 两个容易误解的点（测试抓出来的）

1. **锚点会随每次 assistant 消息前移**。所以"刚调用完"时 delta 恒为 0；
   delta 真正衡量的是"上次调用之后发生了什么"：新用户输入、工具结果、压缩。
   这恰好就是 usage 覆盖不到的区间——设计上非常自洽。
2. **`replace` 的区间是事件 seq，不是消息下标**。日志里夹着 request/header、tool/call，
   用"第 0 条消息"当地址会只遮住半截。已加 `Session.message_event_seqs()` 做翻译。
   Harness 用 seq 也是同样的原因：seq 是日志的稳定地址。

### 一个 Harness 的防御细节

`usageTokens(usage) >= estimatedAnchorTokens` 才允许把 usage 当锚点。
否则（provider 报的比估算还小）退回估算——因为增量是相对锚点算的，
锚点偏小会把 total 算成负数或严重低估。

### 状态诚实说明

Phase 6 是 TESTED，不是 VERIFIED：估算公式有精确单测，锚点/增量逻辑有行为测试，
但没有真实 provider 的 usage 数值可对照。turn-usage 明确延后，不是遗漏。

## 2026-12-02 — Phase 7：compaction 触发器（完整工程版的第二块）

### 教学六问（compaction 模块）

1. **解决什么问题**：上下文窗口有限，Session 又只增不减。跑到某个时刻，下一次请求必然超窗口。
2. **为什么 Agent 必须需要它**：没有它，长会话最终 100% 失败——不是"可能"，是"必然"。
3. **Harness 对应什么**：`packages/compaction/`（词表与事务内核）+ `compaction-basic`（策略与触发）+ `compaction-tool-result-pruner`（无模型裁剪）。
4. **我们的实现有什么不同**：摘要用确定性 `simple_summarizer` 而非 LLM 调用；未做 overflow 触发、model switch 触发、image offload。
5. **为什么这样简化**：摘要质量属于模型能力，不影响机制学习；overflow 触发需要 `agent/request-error` 钩子和真实 provider。
6. **删掉它会怎样**：Agent 只能处理短会话；或者退化成"直接删历史"，于是 replay/审计/缓存全部失效。

### 三个层次的分离（这是本阶段最重要的认知）

```
触发   threshold = min(window × 0.8, 消息预算 − headroom)   → 什么时候动手
选择   retain = 消息预算 × 0.16，回退到工具配对平衡切点      → 压到哪里、从哪里切
执行   四事件事务；摘要必须比原文小                          → 怎么记录、失败怎么办
```

把三者混在一个函数里，就永远解释不清"为什么压完还是超阈值"或"为什么把工具对切断了"。

### 四个反直觉但关键的细节

1. **`compaction/summary` 不执行遮蔽**。它只记录（摘要、区间、shadow price、provider、model）。
   真正的遮蔽由紧跟其后的一条 `user/message` 完成。拆成两条的理由：一条是**审计事实**，
   一条是**模型视图的一部分**。合成一条，就再也无法分别回答"这次压缩做了什么"和"模型看到了什么"。

2. **切点必须落在工具配对平衡处**。模型发出 tool_call 后必须看到 tool_result，否则下一次请求
   带着悬空的工具请求，provider 直接报错。balance 算法很简单：
   assistant 带 N 个 tool_call → +N，tool/result → −1，balance == 0 才是安全切点。
   Harness 用增量缓存算，我们每次全量算——语义相同。

3. **摘要必须比被遮蔽内容小，否则拒绝压缩**。这不是优化，是防死循环：如果允许"压完更长"，
   就会触发下一轮压缩，无限循环。Harness 有一个专门的 `compaction-loop-repro` 测试防这个。

4. **压缩短区间必然亏本**。摘要消息有固定框架（preamble + `<compacted-summary>` 标签，约 40+ token）。
   压一段 10 token 的对话，光框架就比原文贵。这正是 Harness 用 80%/16% 比例的原因——
   它天然只选大段区间。我们的测试 `test_short_history_is_refused_as_unprofitable` 显式守住这条。

### 一个顺序依赖（很容易写错）

`Agent.run()` 里必须**先压缩、再记录 request/header**。
反过来的话，压缩改了 `surface_generation`，但 header 已经写过 series 判定，
这次压缩导致的"前缀域重置"就漏记了——缓存会以为旧前缀还能复用。

### 失败路径比成功路径更重要

摘要太大、摘要调用抛异常、区间不合法——每一种都必须写 `compaction/end(error)`。
否则日志里留下一个没有配对的 `compaction/start`，下次启动会以为"还有压缩在进行中"而永久卡住。
可检测的半途事务，比内存锁可靠得多。

### 状态诚实说明

TESTED，不是 VERIFIED：机制、事务、区间选择、收缩判定全部有测试，但没有真实 provider 的数值可对照。
`simple_summarizer` 只验证机制，不验证摘要质量——后者要等 Phase 8 接真实 LLM。

## 待形成的理解（后续阶段填充）

- Agent Runtime 是什么？（待 Phase 1）
- Tool Calling 的完整数据形状？（待 Phase 2）
- Context 为什么存在？（待 Phase 3）
- Memory 与 Context 的区别？（待 Phase 4+）
- MCP 解决什么问题？（待 Extension 阶段）
- Plugin 和 Tool 的关系？（待 Extension 阶段）
- 为什么 Home/Mobile 可以成为 Tool？（待 World Adapter 阶段）


## 2026-12-02 — Phase 8：真实 provider（第一次碰真网络）

### 一个 400 教会我的事：会话黏性路由是缓存的前提

- **现象**：第一次 `POST /chat/completions` 返回 400，`type=MissingSessionID`，
  提示"request is missing x-opencode-session and cannot be routed efficiently"。
- **学到**：网关要靠这个头把同一会话的请求**粘到同一台后端**。没有它，请求仍可能成功，
  但每次都落到随机副本上，KV cache 永远命中不了。
- **和 Harness 的关系**：我们的 `request/header` + series 只回答"字节前缀是否可复用"，
  完全不回答"这批字节被送到哪台机器"。**前缀稳定 ≠ 缓存命中**，后者还需要路由亲和。
  这就是 D017 给 `chat()` 加 `request_key` 的原因。

### Cloudflare 1010：默认 UA 会被拦

- **现象**：同样请求，curl 通过，`urllib` 403，body 只有 `error code: 1010`。
- **学到**：1010 是 WAF 的浏览器特征检查，`Python-urllib/3.13` 被当成脚本流量。
  显式设置 `User-Agent` 即可。
- **工程启示**：适配器的"必需头"不只是 Authorization——UA 在某些网关上是硬门槛。
  这类问题单元测试永远发现不了，必须真实打通一次。

### usage 是两套口径，必须做减法

- **现象**：`prompt_tokens=2210`，同时 `opencode.tokens.input=34`、`cache_read=2176`。
- **学到**：OpenAI 语义的 `prompt_tokens` **包含**缓存命中部分；我们的 `TokenUsage`
  四个桶**不重叠**。所以 `input = prompt − cached − cache_write`，
  `total() = prompt + completion`。
- **如果不减**：总量虚高近一倍，`measure()` 拿它当锚点 → 阈值虚高 → 压缩永远不会触发
  （或者反过来提前触发）。这类 bug 不会报错，只会让所有数字静默错掉。

### 缓存是"尽力而为"，不是契约

- **实测**（同一前缀、同一 key）：
  - prompt 234 / 434 / 834，**立刻重发** → 0（写入未完成 / 路由到无缓存副本）
  - prompt 479，工具往返后隔几秒 → **384（6×64）**：短前缀照样能命中
  - prompt 1234 → 768；2934 间隔 3s → 2816；2934 立刻重发 → 0
  - prompt 2934，换 session → 768（内容寻址，但只命中一部分）
- **一处自我纠正**：我一开始把 834 tokens 的 0 命中归因为"低于最小可缓存长度"，
  后来 479 命中 384 直接推翻了它。真正的原因是**写入异步 + 副本路由**，
  而 64 只决定"命中量的对齐单位"，不是"能不能命中的门槛"。
- **学到**：`cached_tokens` 是**观测值**。任何"按缓存命中率做决策"的设计都是错的；
  能依赖的只有 `prompt_tokens`（真实压力）和我们的启发式增量。
- **和 Harness 的关系**：Harness 的 e2e 测试也只是断言"cacheReadTokens > 0"（存在性），
  不断言具体命中多少——现在我知道为什么了。

### 工具往返的真实形状

- **学到**：`arguments` 是**字符串**不是对象；`content` 可以是 `null`；`finish_reason` 是
  `tool_calls` / `stop` / `length`。`length` 意味着回答被输出上限截断——必须记进日志，
  否则事后只能看到"话说到一半"。
- **容错**：模型偶尔产出非法 JSON 参数（多逗号/少括号）。正确处理是"记下错误、用空参数执行、
  让工具错误回到模型"，而不是抛异常炸穿循环。

### 真实摘要器：把 Mock 换成真模型，形状完全不变

- **做法**：`Compactor(summarize=...)` 注入一个"调同一个模型"的函数即可，压缩事务一行没改。
- **两个细节**：摘要请求也带同一个 `request_key`（复用前缀，否则白花钱）；
  提示词里给硬字数上限（`Compactor` 会断言"摘要必须比原文小"，只说"总结一下"很容易超）。
- **实测**：6k 窗口、retain 800，9 段历史（≈19k 字符）→ 118 字摘要，遮蔽 `[0,13]`，
  下一请求从 4.6k tokens 降到 3.3k，且 cached 命中 3072。

### 六问自检（Phase 8）

1. **它解决什么问题**：让 Agent 能真的说话/调工具，而不是只在 mock 里跑。
2. **没有它会怎样**：所有机制都只是"看起来对"，usage 口径、缓存、区域限制一个都验证不了。
3. **边界在哪**：适配器只管翻译和传输，不做历史管理（历史唯一权威是 Session）。
4. **数据怎么流**：Session → 投影 → Context → wire JSON → HTTP → 解析 → LLMResponse → 日志。
5. **失败会怎样**：4xx 立即抛 `LLMError`（带 provider 的 error.type）；5xx/429 退避重试；
   参数 JSON 非法降级为"工具执行错误"回到模型。
6. **怎么验证**：21 个离线测试守翻译逻辑 + `real_run.py` 守真实链路（工具往返 / 锚点 / 缓存 / 压缩）。


## 2026-12-02 — Phase 8.5：usage 口径必须显式分派

- **问题**：`input = prompt_tokens − cached − cache_write` 只对 OpenAI 语义成立。
- **学到**：各家对"输入总量"的定义不同——OpenAI 的 `prompt_tokens` 含缓存，
  Anthropic 的 `input_tokens` 不含缓存。同一公式套两家，必有一家静默算错：
  全缓存时 anthropic 会算出 `max(0, 34−2176)=0`，缓存被计两次。
- **做法**：`usage_schema` 配置 + 两个映射函数；配置期校验未知值直接报错，
  绝不"猜着跑"。测试用同一笔真实调用（prompt 2210 = input 34 + cached 2176）
  的两种表达，断言四桶完全相同。
- **启示**：wire 格式和记账口径是两个独立维度。网关可以用 OpenAI 的 wire 转卖
  Claude，但 usage 仍是 Anthropic 口径——两个维度都要能配。


## 2026-12-02 — Phase 9：为什么工具调用必须是流水线

### 核心问题不是"函数能不能跑"，而是"这句话能不能变成动作"

- **学到**：Phase 2 的 `ToolExecutor` 只回答前者。真实风险在后者——模型说一句
  "删掉这个目录"，如果执行路径上没有策略，它就成了不可逆事实。
- **所以**：把调用拆成三段，策略挂在段上：
  `prepare（策略/审批/守卫）→ dispatch（执行外壳 + 本体）→ complete（结果改写/打回）`。
  Agent 循环因此完全不需要知道"有没有权限系统"。

### 不调 next() 就是否决，而不是抛异常

- **为什么**：抛异常做否决会炸穿循环，而且**跳过 post-execute**——审计就断了。
  正常返回一个 deny 决定，才能让结果继续走完"回到模型"的路径。
- **一个真实事故形状**：`next()` 被调用两次 = 工具执行两次。下单、转账、
  发消息都经不起这个。所以 waterfall 里双调用直接 `RuntimeError`。

### guard 必须在 waterfall 放行之后

- **学到**：waterfall 是"可插拔策略"，插件可以加；guard 是注册表层的硬约束。
  如果先查 guard 再跑策略，插件就能在 guard 之后放行一条本该被禁的调用。
  顺序不是风格问题，是安全边界。

### 审批不可用时降级为拒绝，而不是放行

- **学到**：`ask` 的四种 outcome（allowed-once / rejected / cancelled / unavailable）
  里，后三种全部变成 deny。没有审批通道时**默认拒绝**——这是安全默认值。
  偷偷放行等于把"需要人确认"变成"没人确认也算同意"。

### post-execute 的两条硬规则

1. `content` 和 `value` 不能同时替换：下游不知道该信哪个投影。
2. **失败结果不能用 value 洗白**。可以改写文案（脱敏），但 `is_error` 必须保留——
   否则审计日志会记录"成功"，而现实是磁盘已满。

### 并发是优化，猜错是事故 → fail-closed

- **学到**：只有 `is_concurrency_safe(args) is True` 才并发；未声明、False、
  甚至分类函数抛异常，一律当独占。Harness 的注释直接写 "fail-closed"。
- **另一个反直觉点**：执行可以乱序完成，但**结果结算必须按模型给的顺序**。
  否则模型看到的 tool 结果顺序和它的 tool_calls 对不上，provider 可能直接报错。

### Python 的现实限制：超时救不了副作用

- **学到**：线程杀不掉。`future.result(timeout)` 只是在超时后"先返回一条错误"，
  被调函数仍在后台跑完。所以有副作用的工具必须自己支持取消，
  不能指望流水线兜住。Harness 用 AbortSignal 让工具**协作退出**，
  但也明确写了 "started bodies drain"。

### 六问自检（Phase 9）

1. **解决什么问题**：把"模型的一句话"变成受控、可审计、可拒绝的动作。
2. **没有它会怎样**：任何工具都能被模型直接执行；权限/审批只能写在循环里，越加越乱。
3. **边界在哪**：流水线管"能不能执行、结果长什么样"，不管"要不要执行"（那是模型的决定）。
4. **数据怎么流**：ToolCall → context → pre 决策 → guard → 执行 → post 决策 → ToolResult。
5. **失败会怎样**：工具失败/被拒 → 错误结果回到模型（可自纠）；策略/外壳崩溃 →
   最终错误、跳过 post（流水线故障不冒充工具结果）。
6. **怎么验证**：37 条离线测试；计时断言验证并发与串行；Agent 集成测试验证策略真的生效。


## 2026-12-02 — Phase 10：记忆为什么不能是"每轮拼进 system prompt"

### 先说结论：Harness 没有 Memory 模块，它有两套机制

- **纠正一个我之前的说法**。我先前说"dsh 没有独立 Memory 模块"，这话只对一半：
  - `packages/context/agent-instructions/`：375 行主文件 + 5 个配套文件，
    读 `AGENTS.md`/`CLAUDE.md`，去重、`.local` 叠加、字节预算、变更追踪
  - `docs/user/guide/mcp-memory.md`：接第三方 MCP 记忆服务，框架只桥接
- **学到**：不是"没做"，是**按职责拆到两个包**。`packages/context/` 管
  "记忆怎么进上下文"，`packages/mcp/` 管"记忆怎么被检索"。
  这个拆法本身就回答了"我们该做哪一半"。

### 为什么注入必须是一次性的

- **反例**（最容易想到的做法）：每次 build 都读文件、拼进 system prompt。
- **后果一**：system 在最前面，文件一改整段前缀作废。模型那边是整段历史重算。
- **后果二**：没法回答"这一轮看到的记忆和上一轮是不是同一份"。
- **后果三**：审计空白——谁在什么时候改了记忆，日志里没有痕迹。
- **正解**：写成一条带 `source` 的 user message，只写一次；变了追加一条
  "完整替换"。dsh 的注释写得很直白：baseline 是 durable context，不是每轮配置。

### 变更用"全量替换"而不是"增量补丁"

- **为什么**：补丁要算 diff。diff 算错（删了一条、顺序变了）不会有异常，
  只会让后续所有轮次带着一个错位的记忆视图，且无从发现。
- **全量替换的语义是"以我为准"**，容错得多。代价是重复字节，
  但记忆本身被预算限死在 8KB，这个代价可以接受。
- **dsh 更细**：它用 `changes` 数组记录 set/replace/remove + digest，
  能精确到"哪个 scope 的哪个文件变了"。我们简化成"整体换一份"，
  在单作用域下够用，多设备时要回来补。

### 两个静默失败的坑（这次最值钱的部分）

**坑一：压缩会吃掉记忆，而且不报错**

- 基线是日志第一条，`select_compactable_range` 从最老的开始选。
  第一次压缩就把基线遮了。
- 表现不是崩溃，是"模型突然忘了用户叫什么"。你会以为是模型变笨、
  或者 prompt 写得不好，实际是上下文被自己的压缩逻辑删了。
- **解法**：`protected` 标记 + 选区间时跳过头部保护区；如果 protected
  落在区间中间（记忆更新追加在历史中间时会这样），切点回退到它之前。
  **宁可少压，不能吞记忆**。

**坑二：旧基线还留在视图里**

- 更新是追加式的，日志里同时躺着新旧两份。两份都在上下文里 = 白花 token
  + 模型可能把两套规则叠起来执行。
- **第一反应是用 `surface_op`**（我们已经有的区间遮蔽）。**不行**：
  update 追加在尾部，要遮的是头部那条，中间隔着正常对话，
  区间遮蔽会把对话一起吞掉。
- **解法**：加 `supersedes` 标记，投影时同 key 只保留最后一条。
  这条规则比区间遮蔽弱（只能"整类取代"），但正好匹配记忆的语义。

### 指纹不能算措辞（一个自己写出来的死循环）

- 一开始 `digest = sha1(渲染文本)`。然后发现：基线写 D1，下一轮渲染
  带"这是完整替换"措辞的 D1'，判定"变了"，又写 update……
- **根因**：指纹应该是"内容指纹"，不是"渲染产物指纹"。措辞随写入路径变，
  内容不变。
- **改法**：`digest` 只由 `(tier, scope, key, value)` 序列算。
  测试锁住：`plain.digest == replaced.digest` 而 `plain.text != replaced.text`。
- **一般化**：凡是"用内容判断是否变化"的地方，指纹必须只覆盖内容。
  格式、措辞、空白都不该进去。

### 截断为什么必须一刀切

- 第一版是"超了就跳过这条，继续试下一条"。结果是中间丢了、后面留了。
- 模型读到跳号的碎片，比少读几条更糟——它会以为"缺失的那条被刻意略过"。
- **改成一刀切**：一旦某条放不下，它后面全部丢弃。

### 分层：用户视角比我的更远

- 我原来的方案只有"时间"一个轴（基线常驻 / 历史压缩 / 会话检索）。
- 用户直接指出：**以后接手机和 IoT，记忆要分档分类**。
- 这句话逼出了三个维度：**档位**（谁担保）、**作用域**（谁能看）、
  **寿命**（多久失效）。三者不能混成一个"层"。
- **设备接入真正的难点不是存储，是晋升**：
  原始读数（T3，8万条/天）→ 窗口聚合 → 变化检测 → 归纳（T2）→ 人工确认（T1）。
  每一级必须可回溯来源，否则归纳错了只能整条删。
- **一个容易混的概念**：`覆盖`（更具体优先，可继承）vs `隔离`
  （不同设备互不可见，硬边界）。合成"优先级"一个概念，就会出安全事故。

### 六问自检（Phase 10）

1. **解决什么问题**：让 Agent 跨会话记得住，且不破坏前缀缓存与可审计性。
2. **没有它会怎样**：每次会话从零开始，用户要反复交代同样的背景。
3. **边界在哪**：只负责"记忆怎么进上下文"，不负责检索、不负责写入策略、
   不做跨设备权限。
4. **数据怎么流**：文件 → 解析成记录 → 作用域合并 → 预算裁剪 → 渲染 →
   写成保护事件 → 投影 → 上下文。
5. **失败会怎样**：文件读不到 = 没有记忆（不抛异常）；超预算 = 截断并记账；
   记忆被压缩误伤 = 已用 protected 堵住（这是本阶段的主要修复）。
6. **怎么验证**：30 条离线测试；`main.py` 第 ⑧ 段演示五步
   （解析 / 注入 / 不变不写 / 变更替换 / 压缩不吞）。


## 2026-12-02 — Phase 11：一个被压平的循环，和它欠下的三笔账

### 先承认一个结构性误解

我一直把 `run()` 当成"Agent Loop"，其实它只是 dsh `turn()` 的**内层**。

```
turn()  ← 外层 while(true)：一个 turn 里可以有多个 step
  step()  ← 内层：一次模型请求 + 它触发的工具批次
```

我们原来把两层压成一层：`for step in range(max_steps)`。功能上没错，
但"这一轮的边界"在日志里消失了。这不是缺一个功能，是**丢了一个坐标系**——
没有边界，就没法说"这轮花了多少"、"这轮怎么结束的"、"哪一轮崩了"。

**一般化的教训**：当你能把两层循环压成一层而功能不变时，先问一句
"压掉的这一层，是不是别人用来定位的坐标系"。

### 三笔账，每一笔都会静默失败

**第一笔：截断被伪装成答案**

```python
return "达到最大步数，停止（防止无限循环）。"
```

这行的毒在于它返回的是**字符串**——和模型正常回答同一个类型、同一个位置。
调用方分不出来，日志里也没有痕迹。于是"这轮为什么没干完"这个问题，
事后再也答不上来。

更糟的是它看起来像是"防死循环"的妥善处理。**保护措施本身没有留下证据**，
这是很典型的一类错误：机制生效了，但没人知道它生效过。

**第二笔：max-tokens 不是粘性的**

一步撞上输出上限后，模型可能继续调工具、后续步正常收尾。
如果让后一步的 `completed` 覆盖前一步的 `max-tokens`，
日志会声称"这轮一切正常"——而实际上有一段回答被切断了。

而这段被切断的文本，是**不可恢复的信息丢失**。日志把它写成"正常"，
等于永久放弃追查。

**这里我还写错过一次**：第一版只在"没有工具调用"时检查 `finish_reason`。
测试 `test_max_tokens_is_sticky` 当场失败——带工具调用的那一步同样可能被切断，
那种文本丢失恰恰是最难发现的（因为后面还有内容，看起来没断）。
教训：**检查点要放在"每次响应"上，不是放在"每种结局"上**。

**第三笔：step/end 会漏**

我一开始想用 `try/except/else`：

```python
try:
    ...
    return content        # ← 这里 return 会跳过 else
except:
    ...
else:
    append_step_end()     # ← 正常路径根本不会执行
finally:
    ...
```

`else` 只在"try 没有异常且没有提前返回"时执行。而我们的正常路径恰恰是 `return`。
所以 `step/end` 只有 `finally` 能保证。**"配对写日志"这类不变式，永远用 finally。**

### 一个真实的命名冲突，被一条现成测试抓出来

`turn/end` 里我本来写 `payload["usage"] = 整轮聚合`。
但 `assistant/message.payload["usage"]` 是"单次调用"的用量对象。
同名不同物。

跑测试时 `test_usage_recorded_in_log_is_replayable` 直接失败：
它用 `"usage" in payload` 找事件，结果从 1 条变成 2 条——把整轮聚合
当成又一次调用了。

**这不是测试太脆，是设计真的混了。** 改成 `turn_usage`。

推广：`payload` 的键是**全日志共享的命名空间**。加键之前要问的不是
"这个键在我的事件里叫什么合适"，而是"这个名字在别的世界里是不是已经是别的东西"。

### 轮次号必须能从日志重建

我本来想用 `self._turn_counter += 1`。这在本进程里完全正确，
但它把"轮次号"变成了运行时状态，而轮次号本该是**日志的属性**。

判断标准很简单：**这个事实，能不能只靠日志回答？**
- 能 → 它属于日志，就该能从日志算出来（`next_turn()`）
- 不能 → 它是运行时状态

Phase 12 一做持久化，这个区别立刻变成 bug：计数器恢复后从 1 重来，
日志里出现两个 turn 1，按轮聚合全错。

### `dangling_turn()`：把"没写完"变成可查询的事实

崩溃的痕迹不是"日志少了一条"，而是"日志多了一个没有对应的开头"。
`turn/start` 有、`turn/end` 没有 → 这一轮没走完。

这个小函数的价值在于：它把"上次是不是崩了"从**猜测**变成了**查询**。
恢复逻辑不需要猜，直接问日志。

### 与 dsh 的一处有意偏离

dsh 的 agent-loop **没有 max steps**（我 grep 过 `maxSteps|max_steps|stepLimit`，零命中）。
它靠"模型不再调工具 + inbox 为空"退出，防死循环交给可取消性。

我们保留了 `max_steps`——在还没有真正取消能力的阶段，硬上限是必要的保护。
但既然是我们自己加的，就必须自己负责说清楚"这一轮是被它截断的"，
所以 `max-steps` 这个取值也是我们独有的（dsh 的 TurnEndReason 里没有）。

**教训**：加了框架没有的保护，就要补上框架不需要的说明。

### 六问自检（Phase 11）

1. **它解决什么问题**：让"这一轮"成为日志里可定位、可聚合、可审计的区间。
2. **没有它会怎样**：算不出单轮花费；截断与成功无法区分；崩溃无从识别。
3. **边界在哪**：只管"边界与结束原因"，不管"能不能中断"（Phase 13）、
   不管"输入怎么排队"（Phase 13）。
4. **数据怎么流**：run() → turn/start → [pre-step → step/start → 请求 → step/end] →
   turn/end(reason, turn_usage)。全程只追加，不改已有事件。
5. **失败会怎样**：异常路径记 `error` 并原样传播；截断记 `max-steps` 抛 `TurnTruncated`；
   `step/end` 靠 finally 保证配对，所以异常也不会留下开放区间。
6. **怎么验证**：26 条离线测试（顺序 / 粘性 / 聚合 / 截断 / 隔离 / 重放）；
   `main.py` 第 ⑨ 段、`real_run.py` 第 [6] 段用真实 provider 出表（两轮共 2111 tokens）。

---

# Phase 12：会话持久化（2026-12-02）

## 先把"持久化"这个词拆开

大多数人以为持久化的难点是"把对象变成字节写进文件"。那是 5% 的工作量。
真正的 95% 在三个问题上：

1. **写一半崩了怎么办**（torn tail）
2. **读回来的东西还能不能当原来的用**（语义还原，不只是结构还原）
3. **两个进程同时写怎么办**（互斥）

dsh 的 README 把这个区别说得很清楚：它的卖点在 "durability, lazy materialization,
torn-tail crash recovery come with the backend"——**耐久性、惰性物化、torn-tail 恢复
是后端自带的**，不是"能写文件"就有的。

## 惰性物化：一个反直觉的设计

`create(header)` **什么都不写**。第一次 `append` 才写 header 并 fsync。

为什么？因为"创建会话"和"这个会话有内容"是两件事。用户点了"新建对话"然后
关掉，不该在磁盘上留下一个只有 header 的空壳。dsh 的原话：
*a created-but-never-appended session leaves nothing on disk*。

代价是"文件何时出现"变得不确定，所以写入路径必须自己保证"header 一定在第一条事件之前"。
这就是 `_ensure_open()` 存在的理由——它把"物化"这个动作收敛到一个地方，
而不是散在每个 append 里 `if not exists: create`。

## 写失败要回滚，不是重试

第一反应会是"写失败就重试"。但重试可能重复写（如果失败发生在 write 之后、fsync 之前）。

正确的做法是 dsh 的：**把文件截断回写入前的位置**，然后抛异常。

```
start = fh.tell()
try:
    fh.write(line); fh.flush(); os.fsync(...)
except:
    fh.seek(start); fh.truncate()     ← 关键
    raise
```

为什么这个细节重要：如果不回滚，文件里会留下半行。下次加载时这半行被
当成 torn tail 丢弃——**丢掉的正是"已经报告过成功"的那条事件**。
系统会认为一切正常，而数据已经少了。

**报成功却丢了，比报失败更糟。** 这是我这一阶段记住的一句话。

顺带一个比 dsh 更严格的选择：我们是**先落盘成功、再进内存**（`Session._append`）。
dsh 是异步批写，只能保证批次粒度；我们同步执行，就能保证"内存里有 ⟺ 磁盘上有"。
这个不变式让"写失败后状态不一致"这一类问题根本不出现。

## torn tail：崩溃的正常产物，不是错误

最后一行没有换行符 → 丢弃，并物理截断。

这一点很容易做反。直觉是"数据缺了一块，应该报错"。但崩溃必然发生在
"写到一半"的位置，报错等于让**所有崩溃过的会话永远打不开**——而它们本来是可以救的。

判断依据只有一个：**有没有换行符**。
- 没有换行符 → torn tail，丢弃
- 有换行符但 JSON 坏 → 真损坏，拒绝

把这两个混成一个"解析失败就丢弃"，会在真损坏时静默丢数据；
混成"都报错"，会让崩溃恢复失效。

物理截断也不能省。不截断的话，下一条新事件会接在半行后面，
那一行永远解析不出来——等于把一条好数据焊死在垃圾上。

## 崩溃修复：两种"没结算"，不能用同一句话

这是整阶段最有价值的一节。

日志里出现"assistant 请求了工具，但没有结果"，有两种可能：

| 情况 | 证据 | 事实 | 给模型的话 |
|---|---|---|---|
| 工具真的开始跑了 | 有 `tool/call` 事件 | 结果未知，**可能已产生副作用** | 只读或幂等才可重试；可能有副作用先核实外部状态 |
| 压根没开始 | 只有 assistant 的 `tool_call` | 没有执行 | 并未执行，可重试 |

用同一句话的后果不是措辞问题，是**资金问题**：模型会对一个可能已经下过单的操作
重试下单。

我们真的用真实 provider 验证了这条路径：

```
造出：turn/start → user → assistant(tool_calls=[calculator]) → tool/call   ← 到此为止
恢复：补 1 条 synthetic tool/result（TOOL_OUTCOME_UNKNOWN）+ step/end + turn/end{interrupted}
续聊：provider 返回 200（不是 400 dangling tool call）
模型："那次调用已开始，但结果没写入，无法证实成功；不过 100/4 是只读幂等的，
      重试不会造成影响" → 重试得到 25.0
```

模型**按提示做了判断**，而不是盲目重试或直接放弃。这说明文案的设计目标达到了：
告诉模型"用什么标准决定"，而不是"出错了"。

还有两个必须注意的顺序问题：

1. **先补 tool/result，再 step/end，最后 turn/end**。反过来会写出
   "turn 已结束、里面还飘着 tool/result"，投影时那条结果被算到下一轮。
2. **合成结果要和真实结果可区分**（`synthetic=True` + 错误码）。
   "工具失败了"和"我们不知道工具做了什么"是两件事，混在一起统计工具失败率就错了。

## 恢复时要重算的两个派生状态

这是"结构还原"和"语义还原"的分界线。事件都读回来了，但有两个值是内存里的：

| 值 | 漏算的后果 |
|---|---|
| `surface_generation` | 恒为 0 → `surface_changed` 永远 False → 压缩后的 series 边界不记录 → 缓存账全错 |
| `next_turn` | 从 1 重来 → 日志里两个 turn 1 → 按轮聚合全错位 |

`next_turn` 在 Phase 11 就写成"从日志算"了，当时只是预防；Phase 12 兑现了它。
`surface_generation` 是这一阶段才发现的——**任何"每次写入 +1"的计数器，
在恢复路径上都必须能重新数出来**，否则它就是一个只活在内存里的谎言。

推广成一句可复用的检查：**恢复后如果某个值没法从日志重算，它就不该存在。**

## 编解码：写读不对称是最阴的 bug

`payload` 里混着对象、tuple、dict。手写编解码的问题是"加字段要改两处"，
漏一处的后果是那个字段在 JSON 里静默消失，读取方拿到 None，**不报错**。

所以规则是：编码和解码写在相邻的两行、且只在一个文件里（`codec.py`）。

用 `$t` 类型标签做通用递归编解码，代价是日志里多几个标签，收益是新增 payload
类型只改两个函数。实测守住的坑：`shadowed_range` 必须是 tuple（变 list 不报错，
直到某天拿它当区间切消息才炸在不相干的地方）。

未知事件的处理复刻了 dsh 的 fail-closed：不认识就拒绝解释整个日志，
除非写入方标了 `ignorable`。理由一句话——**老代码猜新事件，可能重建出
一个看起来正常、实际错误的会话；打不开只是不方便。**

## 文件锁：advisory 的含义

用独立的 `session.lock` 而不是锁日志文件本身，是为了能在日志还不存在时就先锁
（惰性物化要求）。Windows 用 `msvcrt.locking` 锁第 0 字节，POSIX 用 `flock`。

诚实标注：这是 advisory lock，只约束遵守同一套协议的进程；
NFSv3 上 flock 不可靠；Windows 的区域锁按登录会话隔离。
dsh 在 Windows 上用命名内核信号量（无文件系统足迹），那是更彻底的方案，
但我们不需要为教学项目引入那个复杂度。

## 一个"看起来该做但没做"的决定

**没有实现只读打开**。`open()` 一律拿写锁。

看起来该有 `open(id, 'read')`，但一旦有了它，就必须回答"只读打开时遇到
悬空 turn 要不要修"——修就违背只读，不修就给出一个不可用的 Session。
dsh 的答案是"read 打开只解码不发布，write 打开才修复"，代价是两套路径。
我们选择只保留一套，把复杂度留给真正需要它的阶段。

**没做的功能要说出来，不然它会被当成做了。**

## 六问自检（Phase 12）

1. **它解决什么问题**：让会话能跨进程存活，且恢复后能继续对话、继续计费、
   继续压缩——不只是"能读回来"。
2. **没有它会怎样**：进程一退，上下文、用量锚点、压缩历史全丢；
   崩溃后的会话永远打不开（悬空 tool_call 被 400）。
3. **边界在哪**：不管压缩存储、不管多代格式迁移、不管 fork、不管清理、
   不管只读打开；跨进程只保证 advisory 级别的互斥。
4. **数据怎么流**：`Session._append` → `SessionWriter.append` → `codec.dumps_event`
   → 一行 UTF-8 + fsync；反向 `read_log` → `codec.loads_event` → `Session.restore`
   → `repair` 补开口 → 挂 sink 继续写。
5. **失败会怎样**：写失败→回滚长度并抛异常（内存不变）；torn tail→丢弃+截断；
   完整行坏/断号/版本不符→拒绝打开；被占用→SessionLockedError；
   悬空轮次→补合成收尾，绝不打不开。
6. **怎么验证**：45 条离线测试；`real_run.py --resume` 真实链路
   （落盘 2533 字节 → 重开 → resume header → 历史续聊 → 缓存仍命中）；
   崩溃场景用真实 provider 验证 200 而非 400。
