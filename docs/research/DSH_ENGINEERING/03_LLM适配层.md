# 03 · LLM 适配层（`packages/llm/*`）

> 源码：`packages/llm/{llm,llm-deepseek,llm-pi-ai,token-meter,llm-retry,llm-deepseek-account,llm-deepseek-api-key,deepseek-llm-api-extensions,plugin-package-inventory-deepseek}`
> 规模：9 个包，104 个源文件，约 16,400 行
> 这一册回答：dsh 怎么把"一次模型调用"抽象成与 provider 无关的东西。

---

## 3.1 最重要的一件事：dsh 只有 `stream()`，没有 `chat()`

这是与我们实现最大的结构性差异。

| | dsh | 我们的 Universal Agent |
|---|---|---|
| 入口 | `ctx.llm.stream(options)` → `AsyncIterable<StreamChunk>` | `llm.chat(messages, tools)` → `LLMResponse` |
| 完整消息 | **流折叠的结果** | 一等公民 |
| 取消粒度 | 每个 chunk | 每个 SSE 行（Phase 13 才补上） |
| 半截输出 | 天然可保留（已经收到的是 chunk） | 需要额外设计 |

`packages/llm/llm/README.md` 原文：

> A stream returns token-level chunks and **always ends with one terminal `finish` chunk**.

"总是以一个终结 chunk 结束"意味着调用方**只有一条**处理路径：成功、失败、取消都在这条流里终结，不需要 try/catch 三种分支。

### 为什么这个选择更彻底

我们的 `chat()` 返回完整对象，于是"取消时保留已生成内容"必须**额外**做（Phase 13 我们做了 `assistant/message{interrupted:true}`）。dsh 不需要——内容本来就一个一个来，取消时手里已经有一堆 chunk 了。

**判断标准**：如果你的取消语义要求"保留半截输出"，那流式就不是优化，是一等公民。

---

## 3.2 七种 chunk

```ts
type StreamChunk =
  | { type: 'block-start';      index: number; blockType: ContentBlockType }
  | { type: 'text-delta';       index: number; text: string }
  | { type: 'reasoning-delta';  index: number; text: string }
  | { type: 'tool-call-delta';  index: number; id: ToolCallId; name?: string; argumentsDelta: string }
  | { type: 'block-end';        index: number; block: ContentBlock }
  | { type: 'usage';            usage: TokenUsage }
  | { type: 'finish';           reason: FinishReason; replayState?: ReplayEnvelope }
```

### 三条实现约束（源码注释里写死的）

| 约束 | 原因 |
|---|---|
| **`index` 关联交错的 delta** | 模型可以同时输出文本和工具调用，块是交错的 |
| **`block-end` 携带组装后的 block** | 消费者不用自己拼 |
| **adapter 在终结 finish **之前**发 usage，之后什么都不发** | 保证"用量一定在结论前到达" |
| **工具参数保持原始 JSON 字符串** | 不在这里解析，避免半截 JSON 报错 |

### 适配器抛异常怎么办

> An adapter implementation may throw, but `LlmRuntime.stream()` **normalizes** that failure to a terminal `error` or `aborted` finish before exposing it to consumers.

适配器作者可以随便抛。运行时把它变成终结 chunk。**调用方永远不需要 try/catch 适配器的异常**——这是"一条路径"的完整含义。

---

## 3.3 五个 FinishReason

```ts
interface FinishReasonMap {
  'stop':       { kind: 'stop' }
  'tool-calls': { kind: 'tool-calls' }
  'max-tokens': { kind: 'max-tokens' }
  'aborted':    { kind: 'aborted'; failure: LlmFailure }
  'error':      { kind: 'error'; failure: LlmFailure }
}
```

注意 `aborted` 和 `error` **都带 `failure`**。这是"结构化失败"的载体：

```ts
interface LlmFailure {
  // provider 的事实原样保留
}
```

`turn/end` 的 `error` 分支直接复用这个结构：

> `error` is always a structured failure: the `LlmError` facts verbatim, or `{ message: errorChain(error), code }` flattened from any other error under the `UNKNOWN` code.

**为什么失败要结构化**：如果只存一句 `"调用失败"`，事后无法回答"是限流、是密钥过期、还是模型拒答"。而这三者的处理方式完全不同。

---

## 3.4 TokenUsage：dsh 的答案是"三件套互斥"

这是本册最重要的发现。

```ts
interface TokenUsage {
  inputTokens: number        // 未缓存输入
  outputTokens: number
  totalTokens?: number       // 完整总量
  cacheReadTokens?: number   // 缓存读
  cacheWriteTokens?: number  // 缓存写
  reasoningTokens?: number
}
```

源码注释（`packages/llm/llm/src/types.ts:174-181`）原文：

> **Counts are DISJOINT**: `inputTokens` is uncached input only; cached input is reported separately as `cacheReadTokens`/`cacheWriteTokens` (**billed input = sum of the three**). Adapters whose providers fold cache hits into a total prompt count (**DeepSeek's `prompt_tokens`**) subtract them out.

### 与我们 Phase 8.5 的对比

| | 我们的做法 | dsh 的做法 |
|---|---|---|
| 抽象层 | `usage_schema = "openai" \| "anthropic"`，记账时按 schema 分支 | **只有一种口径**：三件套互斥 |
| 谁做减法 | 记账方（`input = prompt − cached − cache_write`） | **适配器**，在翻译时就算好 |
| 未知 schema | 配置期报错 | 不存在这个概念 |

**dsh 的方案更本质。** 我们把"provider 的报告口径"泄漏到了记账层，于是下游每个消费者都要知道"这次是哪种 schema"。dsh 让适配器承担归一化，下游只看到一种算术：

```
计费输入 = inputTokens + cacheReadTokens + cacheWriteTokens
```

**这条值得改我们的实现**：把 `_map_usage_openai/anthropic` 的分支从记账层移到适配器，让 `TokenUsage` 只有一种含义。

### `totalTokens` 的别扭之处

注释说它"保留 provider 的总量，或从权威的 aggregate prompt/output 计数器推导；拿不到或不一致时**省略**"。

为什么要省略而不是硬算：如果 provider 报的 total 和三项之和对不上，说明我们对它的口径理解有误。这时候**报错或省略**比给出一个自洽但错误的数字好。

---

## 3.5 `prepareCall()`：把"选择"和"调用"分开

AgentLoop 的流程里有一个容易被忽略的两段式：

```
ctx.llm.prepareCall(config, signal)   ← 绑定适配器，解析默认值
        ↓（同步）
绑定的 prepared call → 经 llm/stream waterfall 真正发出去
```

### 为什么要两段

`packages/core/agent-loop/README.md`：

> `ctx.llm.prepareCall()` validates adapter-owned fields and resolves reasoning-effort and output-token defaults **under the active turn signal**. The loop retains **that exact adapter** through resolution, `request/header` logging, and dispatch.

三个理由：

1. **适配器身份必须在写 header 前确定。** `request/header` 要记 `adapterDefaults`（从具体适配器物化出来的有效字段），不是调用方猜的。
2. **默认值在取消信号下解析。** 解析过程可能需要查模型目录，属于异步；这期间被取消，**system 和 users 都不提交**。
3. **防止中途换适配器。** 从解析到 dispatch 用同一个实例，避免"解析时用 A，调用时用 B"。

### `request/context`：路由元数据

```
request/context = { provider, model, contextWindow?, systemPromptUpdate? }
```

只在**路由、容量、或 system prompt 更新模式变化时**才记录。它不参与请求重建、不参与 header 相等判断、不参与 system section 入院。

**为什么单独一条事件**：这些是"关于这条路的事实"，不是"请求的内容"。混进 header 会让 header 的相等判断变脏。

---

## 3.6 两个适配器

### 3.6.1 `dsh-llm-deepseek`（5,175 行）

DeepSeek Messages 适配器。走 DeepSeek 官方 API 的 messages 协议。

配套三个包：

| 包 | 作用 |
|---|---|
| `dsh-llm-deepseek-api-key` | API key 认证与发现 |
| `dsh-llm-deepseek-account` | 账号认证与发现（OAuth） |
| `dsh-deepseek-llm-api-extensions` | **附加请求字段注册表**——在不改适配器的情况下加 wire 字段 |

最后一个值得注意：它把"官方 API 的新字段"做成了一个**可注册的扩展点**，而不是每次改适配器。这是"能力增加用扩展"在 wire 层的体现。

### 3.6.2 `dsh-llm-pi-ai`（5,978 行，最大的 LLM 包）

基于 `@earendil-works/pi-ai` 的适配器。pi-ai 是一个多 provider 抽象库，所以这个包实际上一次接入了很多家。

它有一个自己的 waterfall：

```
llm-pi-ai/request-headers   ← waterfall，允许插件改请求头
```

### 3.6.3 两个适配器共同遵守的规则

| 规则 | 含义 |
|---|---|
| 请求**深冻结** | loop 构建的请求到达适配器时已 `deep-freeze`，适配器**不能改写** |
| 只有 `tools/execute` 视图能替换 signal | 注册表在进本体前会重新熔合调用方的 signal |
| provider 专属翻译留在适配器 | 服务层没有 wire 代码 |

---

## 3.7 重试：独立成包，不在适配器里

`dsh-llm-retry`（334 行）是一个**独立插件**，挂在 `agent/request-error` 上：

```
agent/request-error  ← waterfall
   返回 { kind: 'retry' } 且不调 next() → 重试
   不处理（调 next() 或返回别的） → 原始错误保持权威
```

### 为什么重试不属于适配器

| 理由 | 说明 |
|---|---|
| 重试是**策略**，不是协议 | 有的部署要重试 5 次，有的要立刻失败 |
| 重试要能看到 session | 它要写 `llm/retry` / `llm/retry-started` 事件 |
| 重试要复用同一次组装 | `agent-loop` 保证"重试不重复 assembly / pre-step / user admission" |

### 重试的两个持久化事件

| 事件 | 作用 |
|---|---|
| `llm/retry-started` | 开始一次重试 |
| `llm/retry` | 重试的结果 |

**为什么重试也要落盘**：一次请求失败了三次才成功，账单上是四次调用。如果日志只记一次，成本对不上。

---

## 3.8 TokenMeter：重放感知的计量

`dsh-token-meter`（1,627 行）是 `ctx.tokenMeter`。

### 它解决的问题

| 问题 | 做法 |
|---|---|
| 请求还没发，怎么知道多大 | 用**启发式估算** |
| 估算不准怎么办 | 用 provider 报的 usage 做**锚点校正** |
| 重放/回放时怎么算 | "replay-aware"——从日志里的 usage 事实重算，不用重新调模型 |

### 三个数字的分层（和我们 Phase 8 的结论一致）

| 层 | 来源 | 性质 |
|---|---|---|
| **消耗** | provider 原样报告 | 准 |
| **压力估算** | 启发式 + usage 锚点 | 近似，用于触发压缩 |
| **缓存命中** | 观测值（`cacheReadTokens`） | 不可预测，只能事后看 |

**这三者不能混。** 用估算去算钱会错；用消耗去判"要不要压缩"会太晚（请求已经付过费了）。

---

## 3.9 请求是怎么被"冻住"的

`packages/llm/llm/README.md`：

> Loop-built requests arrive **deep-frozen**, so extensions and adapters cannot rewrite them.

`packages/core/agent-loop/README.md` 补充了冻结的粒度：

| 冻结对象 | 生命周期 |
|---|---|
| 每条派生消息的**身份** | 第一次请求时冻结，**只在同一个 agent 内复用** |
| 本地规范化 header | 每次请求 |
| 新的 messages 数组 | 每次请求 |
| envelope | 每次请求 |
| **取消信号** | **保持活的**（唯一不冻结的） |

最后一条是关键：其他都冻住，只有 signal 是活的，否则取消无法生效。

---

## 3.10 这一册的七条结论

1. **只有 stream，没有 chat。** 完整消息是流折叠的结果，这是取消语义能做彻底的原因。
2. **流总是以终结 chunk 结束。** 成功/失败/取消一条路径。
3. **适配器可以随便抛。** 运行时归一化为终结 chunk。
4. **TokenUsage 是三件套互斥。** `billed = input + cacheRead + cacheWrite`，减法在适配器里做。
5. **`prepareCall` 先绑定再 dispatch。** 适配器身份在写 header 前确定，默认值在取消信号下解析。
6. **重试是独立插件**，挂在 `agent/request-error` 上，且要落 `llm/retry*` 事件。
7. **请求深冻结，只有取消信号是活的。**
