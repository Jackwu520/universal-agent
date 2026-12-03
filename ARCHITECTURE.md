# ARCHITECTURE

> 只记录经源码核实的事实与经我们讨论确认的架构。不记录幻想中的未来架构。状态标记见各节。

- 最后更新：2026-12-02（补充：前缀缓存 / compaction / token 预算三项源码核实）

## 一、DeepSeek Harness 侧：源码核实事实（VERIFIED）

源码根目录：`deepseek-harness-master/`。全部路径与符号名来自真实源码。

### 1. 入口链

```
dsh <profile>
  apps/cli/src/bin.ts            runCli()，bin 映射 dsh -> lib/bin.js
  apps/cli/src/args.ts           parseDshArgs()，commander
  apps/cli/src/profile-boot.ts   runProfile() -> composeProfile() -> boot()
  packages/boot/app-boot/src/index.ts   boot()：Context + Loader + 插件树 + auditStartupEntries()
```

关键事实：根配置 `cordis.yml` 是空数组 `[]`；整棵插件树由 bundle → profile → home → `--patch` 逐层叠加。`agent-loop` 是 `requiredStartupEntryIds` 之一，缺失即 `StartupError`。

### 2. Agent Runtime（两个包，职责分离）

- `packages/core/agent`：公开的 `Agent` 句柄 + `AgentRegistry`（`ctx.agents`）。`Agent { readonly id: SessionId }`；`AgentRegistry` 只**跟踪**活着的 agent（`Map<SessionId, AgentEntry>`），**不负责创建**——创建委托给 `AgentFactory`，由 agent-loop 用 `setFactory()` 注册。
- `packages/core/agent-loop`：默认驱动器 `ReactLoopAgent`（`src/agent.ts`）+ 工厂 `AgentLoop`（`src/index.ts`）。
- 关系：接口与实现分离，驱动器可替换。Session 与 Agent **严格一对一**，共享同一个 `SessionId`（`AgentRegistry.enter()` 强制校验 `id === agent.session.id`）。

### 3. Agent Loop（核心控制流）

`packages/core/agent-loop/src/agent.ts`：

- `Phase` 三态：`idle` / `maintenance` / `running{turn, step, wakeRequested}`
- `kick()`：`while (await this.turn()) {}` —— 有排队输入就开下一个 turn
- `turn()`：`session.append('turn/start')` → `while(true)` 逐 step → `session.append('turn/end')`
- `step()`：`while(true)` —— prepareRequest → 流式调用 LLM → 落 `assistant/message` → 抽 `tool-call` → `tools.execute()` → 有结果则回填 inbox 再跑一次模型
- 停止条件：pre-step reject（blocked）、空消息（completed）、max-tokens、无 tool-call（completed）、工具 `concluded`、取消/中断
- Turn/Step **不是类实例**，是 `number` 序号 + `SessionEventMap` 事件（`turn/start`、`turn/end`、`step/start`、`step/end`；step 定义 = "一次模型调用 + 它请求的工具执行"）

### 4. LLM 调用

- `packages/llm/llm/src/index.ts`：`LlmRuntime`（`ctx.llm`）+ 抽象 `LlmAdapter`，唯一必需方法 `stream(options): AsyncIterable<StreamChunk>`
- agent-loop 调用点：`agent.ts:471` `preparedCall?.stream(request) ?? llm.stream(request)` → `for await` 消费
- 具体适配器：`packages/llm/llm-deepseek/src/adapter.ts` → `fetch(${baseURL}/messages)` + SSE 解析
- 请求体来自 `session.deriveMessages()`（完全由日志派生），工具 schema 由 system-prompt 组装后写入请求

### 5. Tool 系统

- `packages/core/tools/src/contracts.ts`：`ToolDefinition`（含 `execute`、`output`、`timeoutMs`、`isConcurrencySafe` 等）、`ToolResult { content, isError, meta }`
- 注册：`ToolsService.register()`（`index.ts:166`），作用域化，近处遮蔽远处；root registry 决定模型可见工具
- 流水线（`pipeline.ts`）：`prepare()`（waterfall `tools/pre-execute` → approval → guard）→ `dispatch()`（waterfall `tools/execute` → `execute()`）→ `complete()`（waterfall `tools/post-execute` → `finalizeContent` → `tools/result`）
- 写回：`batch.ts` `BatchSettlement.commit()` → `session.append('tool/result')`
- waterfall 机制：`vendor/cordis/src/events.ts:250` —— 洋葱式 `next()` 链，不调用 `next()` 即否决
- 并发：`DEFAULT_MAX_PARALLEL_TOOL_CALLS = 10`，仅 `isConcurrencySafe === true` 可并行，其余 fail-closed 排他
- 审批：`packages/interaction/user-approval`；超时：`packages/guard/timeout-policy`；沙箱：`packages/sandbox/*`
- 两种 root：`tool-registry-native`（工具直连）、`tool-registry-ptc`（只暴露 `run_code`，工具作为程序内 SDK 间接调用）

### 6. Context / Session / Memory（源码结论）

- **Session = 事实层**：`packages/core/session/src/index.ts` 的 append-only `SessionEvent` 日志；`deriveMessages()`（:778）投影成模型可见 messages；投影规则在 `src/surface.ts:120`。`SessionStore` 只是内存 Map，**明确不实现持久化**；持久化在独立包 `packages/session/session-persistence-jsonl|sqlite`（zstd 压缩、generation 迁移）。原则："模型可见即已记录"。
- **Context = 注入层**：**没有单一 context 核心模块**。散落在 `AssembleContext`、`PromptContext`、`RuntimeContextProjection`（`agent-loop/src/runtime-context.ts`）、`RequestContext`、`packages/context/*` 贡献者。注入靠 `agent.inject()`（`agent.ts:184` → `send(..., 'next-step', false)`），最终落成 `user/message` 事件。system prompt 组装在 `packages/core/system-prompt/src/index.ts` 的 `SystemPrompt.assemble()`。
- **Memory = 非一等公民**：源码中**没有**内置 memory 服务、类或 remember/recall API。承担记忆效果的是：Session 事件日志 + 运行时上下文快照 + `session-reference`（跨会话引用）+ subagent 结算回注 + 持久化后端。外部 MCP memory server 只是可选配置示例（`apps/cli/config/examples/mcp-memory/`）。

### 7. 被省略的三项 Context 工程机制（2026-12-02 补充核实，VERIFIED）

> 起因：用户质疑"DeepSeek 的 Context 就这么简单？前缀缓存、上下文压缩你是不是省略了"。
> 结论：**确实省略了，三项都真实存在**。前六节的映射描述不完整，以本节为准。

#### 7.1 前缀缓存 / KV cache 复用

- **不是 Anthropic 式显式 `cache_control`**：已核对 `packages/llm/llm-deepseek/src/serialize.ts` 全文与 `wire-types.ts`，请求体里**没有** `cache_control` 字段。`llm-pi-ai/src/catalog.ts` 里有 `CACHE_CONTROL_FORMATS`，但那是多提供商兼容层的能力声明（值仅 `anthropic`），base bundle 里是 dormant 挂载。
- **真实机制靠"字节稳定的前缀"隐式命中 DeepSeek 服务端 KV cache**：
  - `packages/core/session/src/request-header.ts`：`canonicalHeader()` / `headerEquals()` / `foldRequestHeader()` —— 把"某请求在哪个 header 下构造"变成可从日志重建的规范快照。
  - `packages/core/session/src/types.ts`：`EpochHeader`、`RequestContext`、`RequestHeaderReason = 'initial'|'resume'|'change'|'series'`。
  - `packages/core/agent-loop/src/agent.ts:637-725` `buildRequest()`：`request/header` + `request/context` 事件；`startsSeries` 标记前缀域边界；`markAgentLoopRequest(Object.freeze(...))`。
  - `packages/llm/llm/src/call-config.ts`：`markAgentLoopRequest()` / `isAgentLoopRequest()` —— 冻结请求，监听器只读不改，保证请求是日志的纯函数。
  - `packages/llm/llm-deepseek/src/serialize.ts:107-128`：system 文本累积拼接、同角色消息合并、顺序严格来自 `deriveMessages()`；`systemPromptUpdate === 'in-history'` 时 system 变更**追加在已缓存历史之后**而非改头部。
  - `packages/llm/llm-deepseek/src/translate.ts:35-44`：`cache_read_input_tokens` → `cacheReadTokens`、`cache_creation_input_tokens` → `cacheWriteTokens`，计入 `totalTokens`。
  - **端到端证据**：`packages/core/agent-loop/tests/request-cache.e2e.ts:79-111` —— 真实 API 测试断言首请求之后每次 `usage.cacheReadTokens > 0`。
- 何时前缀失效：surface `replace` 遮蔽、system head 改写、工具 schema 重排、模型/路由切换。所以代码用 `request/header` + `startsSeries` + `in-history` 精确标记边界。
- 归属：**core 原语 + llm 适配器**，由 base bundle 默认挂载；不是 experimental。

#### 7.2 上下文压缩 / compaction

- **完整实现，5 个子包**，在 `packages/compaction/`，由 `packages/bundle/base/cordis.patch.yml` 默认挂载（第 367-373、447-457 行）：
  - `compaction/`：`CompactionEngine`（抽象方法 `compactIfNeeded` / `compactNow` / `compactRegion`）、`CompactionTrigger = 'pressure'|'context-overflow'`、`src/types.ts` 的 `compaction/start|summary|end|prune` 事件、`src/tool-pairing.ts` 保证 tool-call/result 不被切开。
  - `compaction-basic/`：`BasicCompactionEngine`、`_registerAutomaticCompaction()` 注册三类触发（agent/pre-step 压力、agent/request-error 的 CONTEXT_WINDOW_EXCEEDED、模型切换）；`compactPressure()`；`src/region.ts` 的 `selectCompactableRange()` / `compactSurfaceRegion()` / `commitCompactionBody()`；`src/summarizer.ts` 的 `summarizeWithLlm()` + 固定 8 段 `COMPACTION_INSTRUCTION`。
  - `compaction-tool-result-pruner/`：超大工具结果按 head/middle/tail 裁剪（默认 8192/4096/1024 code points），写 `compaction/prune` 影子价格事件。
  - `compaction-image-offload/`：图片超预算替换为占位符 + retry。
  - `command-compact/`：`/compact` 命令。
- **关键机制：replace 遮蔽，不是删日志**。`commitCompactionBody()`（`region.ts:477-528`）append `compaction/summary`，然后 append `user/message` 带 `surfaceOp: { op:'replace', startSeq, endSeq }`。原事件留在日志可回放，但从 `deriveMessages()` 的模型视图里消失。这正是 Phase 4 要学的 surface 机制的生产级用法。
- 压缩时的 summary 调用**刻意复用会话自身前缀**（`buildSummarizationInput()`、`summarizeWithLlm()` 把 instruction 作为最后一条 user message），保住 KV cache。
- 默认参数（`compaction-basic/src/config.ts`）：`thresholdRatio = 0.8`、`retainRatio = 0.16`、`headroomTokens = 65536`；阈值公式 `floor(min(contextWindow * 0.8, contextWindow - reservedCompletionTokens - headroom))`。
- 归属：独立顶层组 `packages/compaction/`，**不是 core，也不是 experimental**，但由 base bundle 默认挂载（即生产默认行为）。

#### 7.3 token 预算 / 计量

- `packages/llm/token-meter/src/index.ts`：`TokenMeter.measure(session, header)` → `TokenMeasurement`（`totalTokens`、`surfaceTokens`、`nodes`）、`contextPressure()`、`estimateMessage()`；`usageTokens()` = input + cacheRead + cacheWrite + output。
- `src/estimate.ts`：`CHARS_PER_TOKEN = 4`、`BLOCK_OVERHEAD = 4`、`ROLE_OVERHEAD = 4` —— **固定密度启发式**，不是精确 tokenizer（注释："used until exact tokenization is needed"）。
- `maxTokens` 落点：`llm-deepseek/src/serialize.ts:154`；`EpochHeader.adapterDefaults.maxTokens`；`RequestContext.contextWindow`。
- 重要分工：**`SystemPrompt.assemble()` 本身不读 token 预算**。预算通过 compaction 的 `agent/pre-step` / `agent/request-error` 监听器以副作用方式生效——压缩成功后 surface 被 replace，下一 step 重建 system head 并记为新 request series。
- 归属：`packages/llm/token-meter`，base bundle 默认挂载。

#### 7.4 三项机制的归属分类（纠正"core vs 外围"的二分）

| 层 | 内容 |
|---|---|
| `packages/core/` | 原语：request/header、startsSeries、surface replace/shadowedSeqs、system-prompt section/variable/admission、RuntimeContextProjection |
| `packages/llm/` | 适配器与计量：serialize 前缀构造、cache usage 映射、token-meter |
| `packages/compaction/` | 压缩后端（独立顶层组，base 默认挂载） |
| `packages/bundle/` | 只做组合，不含实现（`base/src/index.ts` 只有 `export {}`） |
| `packages/experimental/` | 未找到这些机制的主要实现 |

#### 7.5 为什么我们省略了（诚实说明）

- 它们**不是最小 Agent 闭环的必要条件**：没有缓存和压缩，Phase 1-3 的循环照样跑通。
- 它们**都是成本/容量优化**，前提是已经有稳定的 append-only 日志和 surface 投影——这正是 Phase 4 的内容。在没有 Session 事件日志之前实现 compaction，等于在没有地基的地方盖楼。
- 但**我之前的文档只说"简化"，没有明确指出这三项被完全省略**，这是表述不完整。以本节为准。

## 二、Harness → Universal Agent 映射（DESIGNED，待用户确认）

| Harness（VERIFIED） | 我们的第一阶段 | 处理方式 |
|---|---|---|
| `llm/llm` + adapter | LLM client | 精简：一个可替换调用接口 |
| `core/agent-loop` | Agent loop | 精简：最小循环 + 停止条件 |
| `core/tools`（注册表 + 流水线） | Tool registry + executor | 大幅精简：保留注册表/执行/统一结果，去掉 guard/审批/并发/PTC |
| `core/session` | Session / 消息列表 | 简化：先内存 list，不持久化 |
| `core/system-prompt` | Context builder | 简化：拼 messages + 工具描述 |
| 能力 seam / `core/scope` | Tool interface | 预留：World Adapter 的接缝，第一阶段只留概念位置 |
| Cordis / Profile / 沙箱 / 审批 / Subagent / MCP / UI | 暂不实现 | 延后：Core 稳定后再引入 |
| 前缀缓存（request/header + KV cache） | 暂不实现 | 延后：依赖 append-only 日志；接真实 LLM 后才可观测 |
| compaction（5 个子包） | 暂不实现 | 延后：Phase 4 Session 事件日志 + surface 投影之后 |
| token-meter / token 预算 | 暂不实现 | 延后：与 compaction 同期；当前 max_steps 只防死循环 |

### 关键设计洞察（用于指导实现）

1. Harness 把"接口"与"实现"分离（agent vs agent-loop、tools vs root registry）——我们要保留这个思想，但用最简形式。
2. Session 是模型的唯一事实来源，messages 是派生视图——这个"日志优先"的思想值得保留，但第一阶段可用简单 list 代替。
3. Tool 执行要经过统一管线而非直接调用函数——这是 Agent 与聊天机器人的分水岭；第一阶段至少保留"统一 execute 入口 + 统一结果结构"。
4. Memory 不是独立模块——这打破了常见直觉。我们要不要做独立 Memory 模块，是待决策项。
5. Agent Core 与具体世界解耦靠能力接口——第一阶段只需保证 Core 里不出现任何 Home/Mobile 字眼。

## 三、当前真实实现（Phase 12 完成：会话持久化，2026-12-02）

```
main.py                 演示入口（日志 / 投影 / 前缀稳定 / series / 压缩遮蔽）
real_run.py             真实 provider 联调（工具往返 / usage 锚点 / 缓存命中 / 真实摘要压缩）
agent/
  llm.py                LLM(Protocol), MockLLM, Message, ToolCall, LLMResponse
  tools.py              ToolDefinition（含 is_concurrency_safe / timeout）,
                        ToolRegistry, ToolExecutor（末端执行）, ToolResult
  waterfall.py          run_waterfall()（洋葱链：不调 next() = 否决，next 只能调一次）
  tool_pipeline.py      PreDecision/PostDecision/ToolRunContext, ApprovalProvider,
                        ToolPipeline（prepare→dispatch→complete + 并发调度）
  memory.py             MemoryTier(T0~T3), MemoryRecord, MemorySource, MemoryManager
                        （Markdown 解析 / 作用域合并 / 预算截断 / 指纹变更检测）
  turn.py               TurnEndKind / TurnEnd / TurnUsage / TurnTruncated
                        （结束原因 + max-tokens 粘性 + 按轮聚合 + 截断异常）
  context.py            Context（视图快照）, ContextBuilder.build()
  session.py            SessionEvent(frozen), ReplaceOp, Session(append-only),
                        derive_messages()（投影，surface replace 遮蔽）,
                        append_request_header/context(), request_header() 增量折叠
  request.py            CallConfig, RequestHeader, RequestContext,
                        canonical_header, header_equals, fold_request_header,
                        series_boundaries, prefix_fingerprint, shared_prefix_len
  token_meter.py        CHARS_PER_TOKEN/BLOCK_OVERHEAD/ROLE_OVERHEAD,
                        estimate_message/estimate_tools_tokens,
                        TokenMeter.measure()（usage 锚点 + 有符号增量）,
                        TokenMeter.breakdown()（system/tools/messages 构成）
  compaction.py         CompactionConfig/CompactionSpec/resolve_spec（预算解析）,
                        pairing_balance/select_compactable_range（区间 + 工具配对守卫）,
                        Compactor（四事件事务）, simple_summarizer/frame_summary,
                        prune_tool_result（无模型裁剪）
  llm_openai.py         OpenAICompatibleLLM / OpenAIConfig / LLMError / urllib_transport
                        （wire 翻译 + usage 映射 + 重试策略 + 路由亲和头）
  codec.py              encode_event/decode_event + dumps_event/loads_event
                        （$t 类型标签；未知事件 fail-closed 且原样透传）
  persistence.py        SessionStore / SessionWriter / SessionHeader / _FileLock
                        （惰性物化 / fsync / 写失败回滚 / torn tail / seq 校验 / 单写者）
  repair.py             apply_interrupted_closers / RepairReport
                        （补 tool/result + step/end + turn/end{interrupted}）
  core.py               Agent.run()：压缩检查 → 记 header → 计量 → 投影 → Context → LLM
tests/
  test_agent.py         5 个测试（Phase 1+2）
  test_context.py       6 个测试（Phase 3）
  test_session.py       14 个测试（Phase 4）
  test_request.py       18 个测试（Phase 5）
  test_token_meter.py   16 个测试（Phase 6）
  test_compaction.py    29 个测试（Phase 7）
  test_llm_openai.py    30 个测试（Phase 8：wire 翻译 / usage 双口径 / 重试策略 / 端到端假传输）
  test_waterfall.py      5 个测试（Phase 9：洋葱顺序 / 短路 / next 单次）
  test_tool_pipeline.py 32 个测试（Phase 9：deny/ask/guard / post 改写与打回 / 超时 / 并发调度）
  test_memory.py        30 个测试（Phase 10：解析 / 作用域 / 预算 / 指纹 / 取代 / 压缩保护）
  test_turn.py          26 个测试（Phase 11：边界顺序 / 结束原因 / 粘性 / 聚合 / 截断 / 隔离）
  test_persistence.py   45 个测试（Phase 12：编解码往返 / torn tail / 断号 / 崩溃闭包 / 恢复语义 / 文件锁）
合计 257/257 通过
```

数据流（真实运行验证）：

```
user_input
  → Agent.run()
  → session.append_user()
  → 每步:
      _maybe_compact()                       ← pre-step：压力越阈值才动手（Phase 7）
      _record_request_header()               ← 必须在压缩之后，否则漏记 series 边界
      session.derive_messages()              ← 投影（replace 遮蔽在此生效）
      → ContextBuilder.build(投影结果)        ← system + 运行时提示 + 模型视图
      → llm.chat(context.messages, context.tools, request_key=Agent.request_key)
      → session.append_assistant()
      → 若 tool_calls:
            全部 append_tool_call()           ← 执行事实（不进模型视图），先记全部
            ToolPipeline.run_batch(calls)     ← 策略/审批/守卫 → 执行（可并发）→ post
            append_tool_result()（按模型顺序） ← 结算事实（进模型视图）
      → 若无 tool_calls: 返回 content
```

series（前缀可复用的域）重置条件：

```
initial（首次） / resume（复用已有日志）
change（header 变：config 或工具 schema）
series（system 指纹变 / surface_generation 变：压缩改写过历史）
同一 Turn 内多 step：不重置（前缀天然稳定）
```

压缩事务（Phase 7，与 Harness commitCompactionBody 严格同形）：

```
compaction/start              拿锁（崩溃可检测半途事务）
compaction/summary            摘要 + shadowed_range + shadowed_seqs + shadow price
                              （log-only，无 surface_op、无 message）
user/message (+surface_op)    真正执行遮蔽；文本是 frame 过的摘要
compaction/end                释放锁；失败时带 error
```

三个层次的分离（Phase 7 的核心认知）：
- **触发**：`threshold = min(contextWindow × 0.8, 消息预算 − headroom)`
- **选择**：尾部保留 `retain = 消息预算 × 0.16`，且回退到工具配对平衡切点
- **执行**：四事件事务；摘要必须比被遮蔽内容小，否则拒绝

与 Harness 的对应关系（Phase 7 后更新）：
- `Session.append_*()` ↔ `session.append()`（append-only，frozen 事件）
- `Session.derive_messages()` ↔ `deriveMessages()`（投影 + surface replace 遮蔽）
- `append_summary_with_replace()` ↔ `commitCompactionBody()`（compaction/summary + surfaceOp）
- `request.py` ↔ `core/session/src/request-header.ts`（canonicalHeader/headerEquals/foldRequestHeader）
- `_record_request_header()` ↔ `agent.ts buildRequest()` 的 header 部分（initial/resume/change/series）
- `surface_generation` ↔ Harness `session.surface.contentGeneration`（压缩后强制新 series）
- `prefix_fingerprint()` / `shared_prefix_len()` = 我们自加的诊断工具（Harness 靠真实 wire bytes + e2e 断言 cacheReadTokens）
- `TokenMeter.measure()` ↔ `packages/llm/token-meter` 的 `measure()`：usage 锚点 + 只估算锚点之后的 delta
- `estimate_message()` ↔ `estimate.ts`：CHARS_PER_TOKEN=4、BLOCK_OVERHEAD=4、ROLE_OVERHEAD=4
- `TokenUsage.total()` ↔ `usageTokens()`：input + cacheRead + cacheWrite + output（reasoning 已在 output 内）
- `TokenMeter.breakdown()` ↔ `ContextBreakdownProjection`：system/tools/messages 三项构成
- `select_compactable_range()` ↔ `region.ts selectCompactableRange()`（尾部累加 + 回退到平衡切点）
- `pairing_balance()` ↔ `tool-pairing.ts`（assistant tool-call +N / tool-result −1，balance==0 才可切）
- `resolve_spec()` ↔ `config.ts resolveCompactSpec()`（min(窗口×ratio, 压力预算)；retain 必须 < threshold）
- `Compactor.compact()` ↔ `compactSurfaceRegion()`（start→summary→replace→end；失败必写 end(error)）
- `simple_summarizer` ↔ `summarizeWithLlm()`（Harness 复用会话前缀以命中 KV cache；我们尚未接真实 LLM）
- `prune_tool_result()` ↔ `compaction-tool-result-pruner`（threshold 8192 / head 4096 / tail 1024）
- 未实现（明确延后）：compaction 的 overflow 触发（`agent/request-error`）、model switch 触发、
  image offload、route 图像定价、turn-usage（需 turn/step 边界）
- `ToolExecutor` ↔ `ToolExecutionPipeline`（waterfall/guard/并发未做，后续 Phase）
- `Agent.run()` ↔ `ReactLoopAgent.step()+turn()`（turn/step 分离、inbox 未做）
- `MockLLM` ↔ `LlmAdapter`（接口形状不同，但同为可替换 seam）
- `OpenAICompatibleLLM` ↔ `llm-deepseek/src/adapter.ts`（wire 翻译 + usage 映射 + 传输策略）
- `OpenAICompatibleLLM.chat(request_key=...)` ↔ Harness 请求级路由元信息（`RequestContext` 的路由侧）
- `OpenAICompatibleLLM.parse_response()` ↔ `dsh-llm` 的响应归一化（tool_call/usage/finishReason）
- `make_summarizer()` ↔ `summarizeWithLlm()`（复用会话前缀；提示词约束摘要必须更短）

### 3.1 Phase 8：真实 provider 适配层（VERIFIED，openai-compatible 路径）

一句话：适配器只做两件事——把内部消息翻译成 wire 格式、把响应翻译回内部结构；
真正的难点全在**两边口径不一致**的地方。

**wire 翻译的三条硬规则**

| 内部 | wire | 踩错会怎样 |
|---|---|---|
| `Message(tool_calls=[ToolCall(arguments=dict)])` | `assistant.tool_calls[].function.arguments` = **JSON 字符串** | 发 dict 被 400；解析不回则工具永远得不到参数 |
| `Message(role="tool", tool_call_id=...)` | `tool_call_id` 必须与 assistant 那条的 id 相同 | 悬空工具请求，多数 provider 400 |
| `tools=[]` | **省略整个字段** | `"tools": []` 与"无此字段"在部分网关语义不同，还会造成 header 伪变更 |

**usage 口径：两套 schema，必须分派**（`UA_LLM_USAGE_SCHEMA`）

| schema | 输入字段 | 处理 | total() |
|---|---|---|---|
| `openai` | `prompt_tokens`（**含**缓存）+ `prompt_tokens_details.cached_tokens` | `input = prompt − cached − cache_write` | `prompt + completion` |
| `anthropic` | `input_tokens`（**不含**缓存）+ `cache_read_input_tokens` + `cache_creation_input_tokens` | 直接取用，**不做减法** | `input + cache_read + cache_write + output` |

实测本网关（openai 口径）：`prompt_tokens=2210`、`cached=2176`，同时
`opencode.tokens.input=34` —— 两套数字互相印证减法是对的。

同一笔调用用两种口径表达，映射结果必须完全相同（`TestUsageSchema` 守住）；
不减（openai）或多减（anthropic），`total()` 就会把同一批 token 计两次，
锚点虚高、压缩阈值迟到——"看起来能跑、数字全错"的典型。

**路由亲和 ≠ 前缀稳定**

- `request/header` + series 解决"字节前缀是否可复用"（我们的 `request.py`）；
- `request_key` 解决"复用请求被路由到哪台后端"（provider 的 `x-opencode-session`）。
本网关缺这个头直接 400 `MissingSessionID`。两者都满足，KV cache 才会命中。
`request_key` 由 Agent 生成（一次会话一个值），随 `chat()` 传入，不进消息字节。

**缓存是尽力而为的**（实测数据，2026-12-02）

| 前缀 prompt_tokens | 第二次请求 cached | 说明 |
|---|---|---|
| 234 / 434 / 834 | 0 | 立刻重发：写入未完成，或路由到无该前缀的副本 |
| 479（工具往返后，间隔数秒） | 384 | 6×64，**短前缀也能量命中** |
| 1234 | 768 | 12×64 |
| 2934，间隔 3s | 2816 | 44×64 |
| 2934，换 session | 768 | 内容寻址、跨会话共享，但只命中一部分 |
| 2934，立刻重发 | 0 | 写入异步 |

两个结论：
1. 命中量**恒为 64 的整数倍**（provider 的 cache block 粒度），所以"部分命中"是常态；
2. `cached=0` 不等于"前缀太短"——短前缀也能命中（384）。主因是**异步写入**与**副本路由**。
   因此命中率是观测值，不是契约：计量锚在 usage 上，不假设缓存一定命中。

**传输策略**

- 重试：408/409/429/5xx + 网络错误，指数退避 1.5→3→6s；4xx 不重试（重试只是多花钱）。
- 错误分类：`LLMError(status, code)` 保留 provider 的 `error.type`（如 `RegionError`）。
- 必需头：`Authorization`、`Content-Type`、`User-Agent`（缺 UA 会被 Cloudflare 1010 拦掉）、
  可选的路由头。**默认 UA 被拦**这件事只有真实网络能暴露。

**真实摘要器**

`Compactor` 的 `summarize` 换成"调同一个模型"，就得到 Harness 的 `summarizeWithLlm` 形状：
摘要请求也带同一个 `request_key`（复用会话前缀），提示词里给硬字数上限（摘要必须比原文小）。
实测：`6k 窗口 / retain 800` 下，9 段历史被压成 118 字摘要，遮蔽 `[0,13]`，
`surface_generation 0→1`，后续请求 token 从 4.6k 降到 3.3k。

**未做（明确标注）**：流式输出（`stream()`）、tool_choice 强制、structured output、
reasoning 正文透传（当前只统计 reasoning_tokens）、overflow 触发的压缩重试。

### 3.2 Phase 9：Tool Pipeline（IMPLEMENTED, TESTED）

Phase 2 的 `ToolExecutor` 只回答"函数能不能跑"；真实风险是**模型把一句话变成不可逆动作**。
所以调用改成三段式，所有策略都挂在阶段上，而不是散在 Agent 里。

```
prepare    pre-execute waterfall  →  ask 解析（审批）  →  guards
dispatch   execute waterfall      →  工具本体（可超时）
complete   post-execute waterfall  →  物化最终 ToolResult
```

**waterfall 的三条语义**（`agent/waterfall.py`）

| 语义 | 作用 | 违反会怎样 |
|---|---|---|
| 同一份 context 贯穿所有阶段 | 中间件就地改 context，不靠返回值传数据 | 每层拷贝会让审批结果、耗时统计丢失 |
| 不调 `next()` = 正常返回否决 | deny/缓存短路的实现方式 | 用抛异常做否决，会炸穿循环、丢掉 post 审计 |
| `next()` 只能调一次 | 防止下游执行两遍 | 工具被执行两次（真实事故：重复下单） |

**决策代数**

- `pre`: `allow` / `deny(reason, code)` / `ask(reason)` / `cancel`
- `ask` 没有审批通道 → **降级为 deny**（安全默认值，Harness 同款）
- `guard` 在 waterfall 放行**之后**才跑：顺序反了，插件就能绕过硬约束
- `post`: `accept(content|value)` / `block(feedback)`；
  两条硬规则——`content` 与 `value` 不能同时替换；**失败结果不能被 `value` 洗白**
  （`is_error` 是事实，改写文案可以，改状态等于让审计说谎）

**错误分层（决定 post-execute 能不能看见）**

| 失败位置 | 结果 | 是否经过 post-execute |
|---|---|---|
| 工具本体抛异常 | `is_error` | ✅ 是（要审计/脱敏） |
| guard / deny / ask 拒绝 | `is_error` | ✅ 是 |
| 策略 stage 自己崩了 | `is_error` + `final` | ❌ 否（流水线故障，不是工具结果） |
| execute 外壳崩了 | 同上 | ❌ 否 |

**并发调度**（对应 `batch.ts`）

- 只对 `is_concurrency_safe(args) is True` 的工具并发；未声明/False/抛异常 → 独占（fail-closed）。
- 独占调用是**屏障**：前后不能与别的工具并发，顺序即模型给的顺序。
- 并发组最多 `max_parallel`（默认 10）；**结果结算永远按模型顺序**，与完成顺序无关。
- 实测：两个 0.15s 安全工具 0.15s 完成；两个写工具 0.30s（串行）；中间插独占则三段串行。

**Python 的现实限制（诚实标注）**

- 线程杀不掉：超时只是"先返回超时结果"，**被调函数仍在后台跑完**。有副作用的工具必须自己支持取消。
- 没有 AbortSignal 协作取消、scope/agent 分层 guard、toolStep 声明、嵌套 PTC 调用。

**与 Harness 的对应**

- `run_waterfall` ↔ `ctx.waterfall()`（Cordis waterfall 事件）
- `PreDecision` / `PostDecision` ↔ `PreToolDecision` / `PostToolDecision`
- `_check_guards` ↔ `ToolsService.checkGuards()`（global + agent chain；我们只有 global）
- `_resolve_ask` ↔ `UserApproval.request()`（allowed-once / rejected / cancelled / unavailable）
- `run_batch` ↔ `executeToolBatch()`（独占屏障 + 滚动并发池 + 模型序结算）
- `ToolDefinition.is_concurrency_safe` ↔ 同名契约（分类失败一律独占）

### 3.3 Phase 10：Memory（IMPLEMENTED, TESTED）

Harness 没有"Memory 模块"，它把这件事拆成两条独立的路：

| 路径 | 位置 | 形态 | 本阶段 |
|---|---|---|---|
| 静态记忆 | `packages/context/agent-instructions/` | 读 `AGENTS.md`/`CLAUDE.md`，注入成消息 | ✅ 复刻 |
| 动态记忆 | `docs/user/guide/mcp-memory.md` | 接第三方 MCP 记忆服务，模型自主读写 | ⬜ 留给 Extension |

这不是遗漏，是职责划分：**"进上下文"是框架的事，"可被检索"是扩展的事**。
`agent-instructions` 在 `packages/context/`，memory MCP 在 `packages/mcp/`——
目录结构自己就是答案。

**四条核心决策**

| 决策 | 选择 | 反面做法会怎样 |
|---|---|---|
| 形态 | Markdown 是人的界面，`MemoryRecord` 是系统的模型 | 直接读写 md：接设备时无法按 scope 过滤，只能重写 |
| 注入 | 写成一条 `memory/baseline` 消息，只写一次 | 每轮拼进 system：文件一改，整段前缀作废 |
| 变更 | 追加"完整替换"事件 | 增量补丁：diff 算错一次，后续永久错位 |
| 保护 | `protected` 标记，压缩跳过 | 不保护：基线在日志头部，第一次压缩就吞掉 |

**四档记忆**（按"谁担保"，不按"重要程度"）

```
T0 规则   人写、只读、最高优先（AGENTS.md）
T1 事实   人写或人确认（MEMORY.md）        ← 本阶段实现这两档
T2 画像   框架归纳，可能错，须带来源        ← 只定义，不实现
T3 事件   设备/会话自动产生，只追加，永不常驻
```

晋升管道（T3→T2→T1）是设备接入时的核心工作量：原始读数 → 窗口聚合 →
变化检测 → 归纳结论 → 人工确认。每一级都必须可回溯到来源，
否则归纳错了只能整条删掉，无从判断影响了多少后续决策。

**作用域（scope）**

现在是单值 `workspace:default`，但它是**字段**不是路径。
设备接入后同一套读取代码要能回答"这台设备该看到哪些记忆"：

```python
resolve_scopes(records, ["user:me", "space:home", "device:kitchen"])
# 从宽泛到具体，同 key 后者覆盖前者（dsh: more specific takes precedence）
```

必须分清两件事：**覆盖**是内容冲突（可继承），**隔离**是权限边界（不继承）。
手机私人记忆不能被客厅音箱读到，这是硬边界，得由框架强制，不能靠模型自觉。

**预算与截断**

`max_bytes` 默认 8192（约 2~3k token）。超了按**整条**截断，一刀切：

- 不按字节切：切一半会得到"用户偏好是：简体"这种断句，模型当成完整事实
- 不挑着塞：跳过长的塞下后面的短的，会产生跳号碎片，比少读几条更易误解
- 从尾部丢：records 按档位排序，T0 在前 → 先丢的是最低优先级

**两个会静默出错的坑**

1. **指纹不能算措辞**。`digest` 只由记录内容算，不由渲染文本算。
   若把"这是完整替换"的措辞算进指纹：基线写 D1 → 下一轮渲染出带措辞的 D1'
   → 判定"变了" → 又写 update → 永远收敛不了。
2. **旧的基线要从视图里消失**。`supersedes` 标记让投影只保留同 key 的最后一条。
   不能用 `surface_op`（区间遮蔽）表达：update 追加在尾部，要遮的是头部，
   中间隔着正常对话，区间会把对话一起吞掉。

**与 Harness 的对应**

- `MemoryManager.sync()` ↔ `agent-instructions` 的 baseline + delta 双事件
- `MemoryRecord` ↔ `InstructionFile`（同样的"内容 + 指纹 + 来源"三件套）
- `supersedes` ↔ 无直接对应（Harness 用 `changes` 数组表达，我们简化成投影规则）
- `protected` ↔ Harness 的 `system/message` 永不压缩（我们在事件粒度上做）
- 明确未做：T2 归纳、T3 存储与聚合、权限域隔离、动态记忆工具

### 3.4 Phase 11：Turn / Step 生命周期（IMPLEMENTED, TESTED）

**先纠正一个结构性误解**：Phase 1~10 写的 `run()` 只是 dsh `turn()` 的**内层**。
外层 `turn()` 是 `while(true)`（一个 turn 里多个 step），内层 `step()` 才是一次模型请求。
我们原来把两层压成一层，代价是"这一轮的边界"在日志里不存在。

```
turn/start {turn}
├─ 每步：pre-step(压缩 + header) → step/start → 请求与工具 → step/end
└─ turn/end {turn, reason, turn_usage}
```

**四个事件都不带 message**，所以它们天然不进模型视图、不计入 token 计量。
这不是巧合，是设计要求：生命周期是**审计层**，混进上下文就等于每次都多付一遍钱。
（`token_meter._fold_event` 第一行 `if ev.message is None: return` 就是这个约定。）

**六种结束原因**（对照 `acp/codec.ts` 的 `turnEndToStopReason` 反推全集）

| 取值 | 含义 | 谁产生 |
|---|---|---|
| `completed` | 模型不再请求工具 | 正常收尾，**唯一成功态** |
| `max-tokens` | 输出被 `max_tokens` 切断（`finish_reason=length`） | provider |
| `max-steps` | 撞上我们自己的步数上限 | **我们加的，dsh 没有** |
| `blocked` | pre-step 拒绝，一个请求都没发 | 预留（当前只有压缩这一种 pre-step，不会拒） |
| `aborted` | 被取消，`reason` 记录 user/parent/disposed/hook | 待 Phase 13 |
| `error` | 循环内异常，`failure` 保留类型与消息 | 任意失败 |

**三个会静默出错的点（本阶段的主要价值）**

1. **`max_steps` 用尽被伪装成答案**。原来 `return "达到最大步数，停止"`——
   返回值是字符串，和模型正常回答没有区别，日志里也没有任何事件。
   于是"这轮为什么没干完"永远答不上来。现在记 `turn/end{max-steps}` 并抛 `TurnTruncated`，
   调用方**必须**显式处理：要么加预算重跑，要么把 content 当"未完成的进展"。
2. **`max-tokens` 必须是粘性的**。一步撞了输出上限之后，后续步骤仍可能正常收尾；
   如果让后者的 `completed` 覆盖它，日志会声称"一切正常"，而实际上有一次回答被切断。
   `sticky_merge()` 守住这条：一旦是 max-tokens，后面不许降级。
   **而且要在每一步都检查 `finish_reason`**，不能只在"没有工具调用"时看——
   带工具调用的那一步同样可能被切断，那种文本丢失是最难发现的。
3. **`step/end` 必须靠 `finally` 写**。`try/except/else` 里 `return` 会跳过 `else`，
   只有 `finally` 能保证"每个 `step/start` 都有配对的 `step/end`"。
   否则异常路径会在日志里留下开放区间，"哪一步挂的"就查不出粒度。

**一个真实的命名冲突**：`assistant/message.payload["usage"]` 是"这一次调用"的用量（对象），
`turn/end` 里本来也想叫 `usage`（整轮聚合，dict）。同名不同物会让所有"找 usage"的代码
（重放、报表、测试）把两种东西混起来数——有一条测试当场就抓到了。
所以改名 `turn_usage`。改名的代价是一行，混用的代价是静默算错。

**轮次号从日志算，不存在对象里**

`next_turn()` 扫日志取最大 turn + 1。理由在 Phase 12 才完全显现：
持久化恢复后，如果编号存在内存计数器里，就会从 1 重来，日志里出现两个 turn 1，
按轮聚合、按轮审计全部错位。**日志是唯一权威，编号也必须能从它重建。**

**`dangling_turn()`：崩溃检测**

进程在某一轮中途死掉，日志最后会留下 `turn/start` 而没有 `turn/end`。
这个方法把这种轮次找出来——恢复时据此判断"上一次没走完"，
而不是当成一轮正常对话接着用。

**与 Harness 的对应**

- `run()` 的 try/finally ↔ `turn()` 的 `finally { append('turn/end') }`
- `TurnEnd` ↔ `TurnEndReason`（union；我们用 kind + 三个可选字段表达）
- `sticky_merge()` ↔ `if (turnEnds.kind !== 'max-tokens') turnEnds = stepEnd`
- `Session.turn_usage()` ↔ turn-usage 投影
- `dangling_turn()` ↔ 无直接对应（Harness 靠 `consumed-work.ts` 的 `accountsForClaim`）
- **仍未做**：`cancel()` / AbortSignal（Phase 13）、inbox 排队、`blocked` 的触发路径

### 3.5 Phase 12：会话持久化（IMPLEMENTED, TESTED, VERIFIED）

一句话：**持久化的难点不是"写出去"，是"读回来之后还能继续用"**。
能读回来只说明格式对；能继续用，要求恢复出的日志对 provider、对计量器、
对压缩器都还是同一份事实。

**五条不能省的机制**（每条对应一种"能写却读不回来"的故障）

| 机制 | 做法 | 不这么做会怎样 |
|---|---|---|
| 惰性物化 | `create()` 不写盘，第一次 `append` 才写 header 行 | 建了会话没说话就留一堆只有 header 的垃圾目录 |
| 写失败回滚 | 写入/fsync 失败 → `truncate` 回写入前长度 | 留下半行，下次加载当 torn tail 丢掉——**丢的是"报告过成功"的数据** |
| torn tail | 最后一行无换行 → 丢弃并物理截断 | 报错等于崩溃过的会话永远打不开（崩溃必然发生在写一半处） |
| seq 连续性 | 加载与追加都校验 `seq == index` | seq 是遮蔽区间的**地址**，断号会让压缩遮错位置且不报错 |
| 单写者 | 独立 `session.lock` + 内核锁 | 两进程交错写 = 坏行，且事后无法判断哪半句属于谁 |

注意最后两条的区别：**完整行里的 JSON 语法错误不是 torn tail**，那是真损坏，必须拒绝。
判断依据是"有没有换行符"，不是"能不能解析"。

**崩溃修复：两种未结算不能用同一句话**

```
有 tool/call、无 tool/result  → TOOL_OUTCOME_UNKNOWN
    工具真的开始跑了，结果未知，可能已产生副作用
    → "只读或幂等才可重试；可能有副作用时先核实外部状态或问用户，不要盲目重试"
只有 assistant 的 tool_call、连 tool/call 都没有 → TOOL_NOT_STARTED
    压根没开始 → "并未执行，可重试"
```

用同一句话的后果不是措辞问题，是**资金问题**：模型会对一个可能已下过单的操作重试下单。

补写顺序固定：`tool/result` → `step/end` → `turn/end{interrupted}`。
反过来会写出"turn 已结束、里面还飘着 tool/result"的日志，投影时那条结果会被算到下一轮。

合成结果必须**与真实工具结果可区分**（`payload.synthetic=true` + 错误码）：
"工具失败了"和"我们不知道工具做了什么"是两件不同的事，混在一起工具失败率就统计错了。

**恢复时必须重算的两个派生状态**

这两项都是内存里的，恢复后如果不重算，"看起来正常"但行为是错的：

| 派生状态 | 漏算的后果 |
|---|---|
| `surface_generation`（= replace 次数 + memory/update 次数） | 恢复后恒为 0，`surface_changed` 永远 False → 压缩后的 series 边界不记录 → 前缀缓存账全错 |
| `next_turn`（= 日志里最大 turn + 1） | 恢复后从 1 重来 → 日志里出现两个 turn 1，按轮聚合、按轮审计全部错位 |

`next_turn` 从 Phase 11 就是按日志算的，所以这里只是"设计终于兑现"；
`surface_generation` 是 Phase 12 才发现要重算的。

**编解码：一个文件、`$t` 标签、未知事件透传**

- 编解码只允许写在 `codec.py` 一处。写读不对称是持久化最典型的 bug：
  tuple 变 list、对象变 dict，**写入时不会暴露**，直到某天压缩拿 list 当区间切才炸。
- 未知事件类型：未标 `ignorable` → 拒绝解释整个日志（猜错 = 重建出错误的会话）；
  标了 → 保留 raw 并**原样写回**（丢弃会让 seq 断号）。
- 实测守住的坑：`shadowed_range` 必须是 tuple；`TokenUsage` 必须还是对象（meter 要调 `.total()`）。

**真实网关验证（2026-12-02）**

```
落盘      13 条事件 / 2533 字节纯文本（1 行 header + 13 行事件）
恢复      request/header 序列 = initial → resume，request_key 沿用
计量      全新 TokenMeter 锚点类型 = usage(502)  ← 锚点确实存在日志里，不是内存里
续聊      问"刚才的结果加 1"答 392（上一轮是 391）→ 历史真的回来了
缓存      恢复后第一请求 cache_read=384 → 历史 + 前缀都没变时缓存仍可命中
崩溃      手工造"有 tool/call 无 result 无 turn/end" → 补合成结果 → provider 200
          模型自己判断"100/4 只读幂等，可重试"并算出 25.0（提示文案被理解，不是被无视）
```

**与 Harness 的对应**

- `SessionStore/SessionWriter` ↔ `JsonlSessionHandle`（我们只有 raw 编码，没有 zstd 分帧）
- `_write_bytes` 回滚 ↔ "a caught write or sync failure rolls the file back to its prior length"
- `read_log` 的 torn tail ↔ "An incomplete final raw line is discarded"
- `apply_interrupted_closers` ↔ `interruptedTurnClosers()`（含 started/not_started 两种文案）
- `_scan` 的三个清空时机 ↔ `ToolCallRecovery.observe()`
- `codec` 的未知事件 fail-closed ↔ `validateStoredEvents()` + `ignorable` 逃生门
- `_FileLock` ↔ `lease.ts` + `win32.ts`（它用命名信号量，我们用锁文件区域锁）
- **未做**：zstd、多代格式迁移（`session-format-vN-to-vM`）、fork seed、
  checkpoint policy、只读打开、日志清理

## 四、目标目录结构（方向，尚未创建）

```
Universal-Agent/
├── agent/       core / loop / llm / context / session / memory
├── tools/       registry / executor / builtin
├── extensions/  mcp / plugins
├── adapters/    home / mobile / browser
├── tests/
└── main.py
```

> 该结构仅为目标方向。实际结构随开发过程形成，不预先创建空目录。
